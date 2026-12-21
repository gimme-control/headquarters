#include "hq.hpp"
#include <sys/stat.h>

namespace hq {
fs::path home, exe;
Options::Options(Args input) {
  auto end = std::find(input.begin(), input.end(), "--");
  args.assign(input.begin(), end);
  if (end != input.end())
    cmd.assign(end + 1, input.end());
}
string Options::get(const string &key, string fallback) {
  auto it = std::find(args.begin(), args.end(), key);
  if (it == args.end())
    return fallback;
  require(it + 1 != args.end(), "missing value for " + key);
  string v = it[1];
  args.erase(it, it + 2);
  return v;
}
bool Options::flag(const string &key) {
  auto it = std::find(args.begin(), args.end(), key);
  if (it == args.end())
    return false;
  args.erase(it);
  return true;
}
string Options::pop() {
  require(!args.empty(), "missing argument");
  string s = args.front();
  args.erase(args.begin());
  return s;
}
void Options::done() const {
  if (!args.empty())
    fail("unexpected argument: " + args.front());
}

void print(Row r, string op) {
  if (op == "logs") {
    std::cout << decode(r.at("chunk"));
    return;
  }
  if (op == "thread") {
    std::cout << r["sender"] << "  " << r["body"] << "\n";
    return;
  }
  if (op == "list" || op == "inbox") {
    std::cout << r["project"] << " #" << r["id"] << "  " << r["status"] << "  "
              << (op == "list" ? r["prompt"] : r["memo"]) << "\n";
    return;
  }
  for (auto &[k, v] : r)
    if (!v.empty())
      std::cout << k << "  " << v << "\n";
  if (r.size() > 2)
    std::cout << '\n';
}
int run(Args input) {
  if (!input.empty() && input.front() == "_pane")
    return pane(input);
  Options o(input);
  bool machine = o.flag("--json");
  if (o.args.empty() || o.flag("--help")) {
    std::cout
        << "hq [--json] COMMAND [--project NAME] [--connect SSH_ALIAS]\n"
           "init | assign PROMPT [--agent NAME] [--machine NAME] [--requires TAGS] [--private]\n"
           "list | workers | inbox [--all] | show/thread/runs/stop/retry/attach ID\n"
           "logs ID [--run RUN] | send/memo/block/resume/resolve ID TEXT\n"
           "worker [--name NAME] [--once] [--interactive] [--concurrency N]\n"
           "       [--drain] [--github] -- PROGRAM ARGS...\n"
           "serve [--worker NAME | --mailbox] [--project NAME]\n";
    return 0;
  }
  auto op = o.pop();
  Client c{o.get("--connect", env("HQ_CONNECT")),
           o.get("--project", env("HQ_PROJECT")),
           env("HQ_MAIL"),
           {}};
  bool agent = !c.token.empty();
  if (agent)
    require(op == "thread" || op == "memo" || op == "reply" || op == "block" || op == "show" ||
                op == "list" || op == "inbox",
            "agent access denied");
  if (op == "serve") {
    auto w = o.get("--worker");
    if (!w.empty())
      name(w);
    if (o.flag("--mailbox")) {
      require(w.empty(), "choose one role");
      w = "#mail";
    }
    require(w.empty() || !c.project.empty(), "restricted serve needs --project");
    o.done();
    serve(w, c.project);
    return 0;
  }
  if (c.project.empty() && op != "init")
    c.project = git(".", {"config", "--local", "--get", "hq.project"});
  require(!c.project.empty(), "run init --project NAME");
  name(c.project);
  if (op == "worker") {
    worker(c, o);
    return 0;
  }
  Row p;
  auto body = [&]() {
    if (o.cmd.empty())
      return o.pop();
    require(o.cmd.size() == 1, "expected one text argument");
    auto v = o.cmd.front();
    o.cmd.clear();
    return v;
  };
  if (op == "assign") {
    p["agent"] = o.get("--agent", "default");
    p["machine"] = o.get("--machine");
    p["tags"] = o.get("--requires");
    p["private"] = o.flag("--private") ? "1" : "0";
    p["prompt"] = body();
    p["base"] = git(".", {"rev-parse", "--verify", "HEAD^{commit}"});
  } else if (op == "inbox")
    p["all"] = o.flag("--all") ? "1" : "0";
  else if (op == "init") {
    auto root = git(".", {"rev-parse", "--show-toplevel"});
    require(fs::weakly_canonical(home) != root &&
                !fs::weakly_canonical(home).string().starts_with(root + "/"),
            "HQ_HOME inside repository");
  } else if (op != "list" && op != "workers") {
    bool target = op == "show" && !o.args.empty();
    if (op == "reply")
      target = o.args.size() + o.cmd.size() > 1;
    if (!agent || target)
      p["id"] = o.pop();
    if (op == "logs") {
      p["run"] = o.get("--run");
      p["after"] = "0";
    }
    if (op == "send" || op == "memo" || op == "reply" || op == "block" || op == "resume" ||
        op == "resolve")
      p["body"] = body();
  }
  o.done();
  require(o.cmd.empty(), "unexpected command");
  if (op == "attach")
    return attach(c.ask("show", p).at(0));
  int count = 0;
  while (true) {
    p["skip"] = to_string(count);
    auto rows = c.ask(op, p);
    // Agent callers must not return success while waiting for the worker to observe the block.
    if (agent && op == "block") {
      for (;;) {
        std::this_thread::sleep_for(200ms);
        auto state = c.ask("show").at(0).at("status");
        if (state == "running")
          break;
        require(state == "blocked", "assignment interrupted before approval");
      }
    }
    if (op == "init")
      git(".", {"config", "--local", "hq.project", c.project});
    if (machine && !count)
      std::cout << "[";
    for (auto &r : rows) {
      if (machine)
        std::cout << (count ? "," : "") << json(r);
      else
        print(r, op);
      ++count;
    }
    if (rows.size() < (op == "logs" ? 32u : 12u))
      break;
    if (op == "logs") {
      p["after"] = rows.back()["id"];
      p["run"] = rows.back().at("run");
    }
  }
  if (machine)
    std::cout << "]\n";
  return 0;
}
} // namespace hq
int main(int argc, char **argv) {
  using namespace hq;
  try {
    std::ios::sync_with_stdio(false);
    std::cin.tie(nullptr);
    umask(0077);
    exe = fs::read_symlink("/proc/self/exe");
    home = fs::absolute(env("HQ_HOME", env("HOME") + "/.local/state/hq-cli"));
    return run(Args(argv + 1, argv + argc));
  } catch (const std::exception &e) {
    std::cerr << "hq: " << e.what() << "\n";
    return 1;
  }
}
