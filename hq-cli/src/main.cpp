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
  if (!input.empty() && input.front() == "_oracle")
    return oracle(input);
  Options o(input);
  bool machine = o.flag("--json");
  if (o.args.empty() || o.flag("--help")) {
    std::cout
        << "hq [--json] COMMAND [--project NAME] [--connect SSH_ALIAS | --local]\n"
           "version | context | capabilities | status | doctor | events ID\n"
           "init | assign PROMPT [--agent NAME] [--machine NAME] [--request-id KEY] [--base latest|submitted|SHA] [--requires TAGS] [--private]\n"
           "list [--limit N] | workers | inbox [--all] [--limit N] | thread ID [--limit N] | show/runs/stop/retry/attach ID\n"
           "logs ID [--run RUN] [--tail BYTES] | send/memo/block/resume/resolve ID TEXT\n"
           "worker [--name NAME] [--once] [--interactive] [--concurrency N]\n"
           "       [--drain] [--github] [--timeout SECONDS] [--log-bytes N] [--machine-slots N] [--gpu-slots N] -- PROGRAM ARGS...\n"
           "serve [--worker NAME | --mailbox] [--project NAME]\n";
    return 0;
  }
  bool local = o.flag("--local");
  auto op = o.pop();
  const bool yes = op == "attach" && o.flag("--yes");
  if (op == "version") {
    o.done();
    if (machine)
      std::cout << json(Rows{build_info()}) << "\n";
    else
      print(build_info(), op);
    return 0;
  }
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
  const bool from_repo = c.project.empty() && op != "init";
  string repo_host;
  if (from_repo) {
    // Read the project and route from the same config invocation. -z separates
    // entries even when an invalid value contains a newline.
    auto config = exec({"git", "config", "--local", "-z", "--get-regexp", "^hq[.](project|connect)$"});
    require(config.code == 0 || config.code == 1, "cannot read HQ configuration");
    size_t start = 0;
    while (start < config.out.size()) {
      auto end = config.out.find('\0', start);
      require(end != string::npos, "incomplete HQ configuration");
      auto entry = config.out.substr(start, end-start);
      if (entry.starts_with("hq.project\n"))
        c.project = name(entry.substr(11));
      else if (entry.starts_with("hq.connect\n"))
        repo_host = name(entry.substr(11));
      else
        fail("missing value in HQ configuration");
      start = end+1;
    }
  }
  require(!c.project.empty(), "run init --project NAME");
  name(c.project);
  auto route = home / "routes" / c.project;
  if (local)
    c.host.clear();
  else if (!agent && c.host.empty() && fs::exists(route)) {
    std::ifstream file(route);
    string host;
    require(bool(std::getline(file, host)), "cannot read pinned coordinator");
    c.host = name(host);
  } else if (!agent && c.host.empty())
    c.host = repo_host;
  if (op == "context") {
    o.done();
    Row info{{"project", c.project}, {"coordinator", c.host.empty() ? "local" : c.host}};
    if (machine)
      std::cout << json(Rows{info}) << "\n";
    else
      print(info, op);
    return 0;
  }
  if (op == "worker") {
    worker(c, o);
    return 0;
  }
  const bool history = op == "list" || op == "inbox" || op == "thread";
  const auto bound = history ? o.get("--limit") : "";
  const int limit = bound.empty() ? 0 : number(bound, 1, 10000);
  const bool newest = op == "thread" && limit;
  Rows messages;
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
    p["request_id"] = o.get("--request-id");
    p["tags"] = o.get("--requires");
    p["private"] = o.flag("--private") ? "1" : "0";
    p["prompt"] = body();
    auto base = o.get("--base", "auto");
    p["policy"] = base;
    if (base == "auto" || base == "latest" || base == "submitted")
      base = "HEAD";
    else {
      require((base.size() == 40 || base.size() == 64) &&
              base.find_first_not_of("0123456789abcdef") == string::npos, "invalid base");
      p["policy"] = "submitted";
    }
    p["base"] = git(".", {"rev-parse", "--verify", base + "^{commit}"});
  } else if (op == "inbox")
    p["all"] = o.flag("--all") ? "1" : "0";
  else if (op == "init") {
    auto root = git(".", {"rev-parse", "--show-toplevel"});
    require(fs::weakly_canonical(home) != root &&
                !fs::weakly_canonical(home).string().starts_with(root + "/"),
            "HQ_HOME inside repository");
  } else if (op != "list" && op != "workers" && op != "status" && op != "doctor" && op != "capabilities") {
    bool target = op == "show" && !o.args.empty();
    if (op == "reply")
      target = o.args.size() + o.cmd.size() > 1;
    if (!agent || target)
      p["id"] = o.pop();
    if (op == "logs") {
      p["run"] = o.get("--run");
      p["tail"] = o.get("--tail");
      p["after"] = "0";
    }
    if (op == "send" || op == "memo" || op == "reply" || op == "block" || op == "resume" ||
        op == "resolve")
      p["body"] = body();
  }
  o.done();
  require(o.cmd.empty(), "unexpected command");
  if (op == "attach" || op == "watch")
    return remote(op, c, c.ask("show", p).at(0), yes);
  int count = 0;
  while (true) {
    const int batch = limit ? std::min(12, limit - count) : 12;
    p["skip"] = to_string(count); // legacy coordinators still understand offsets
    if (history) {
      p["limit"] = to_string(batch);
      if (newest)
        p["newest"] = "1";
    }
    auto rows = c.ask(op, p);
    if (newest && !c.host.empty() && !rows.empty())
      require(rows.front().contains("_newest"), "upgrade coordinator for latest thread reads");
    if (history && rows.size() > size_t(batch))
      rows.resize(batch);
    if (history && !rows.empty()) {
      p["cursor"] = rows.back().at("id");
      if (op == "inbox")
        p["priority"] = rows.back().at("status");
    }
    if (newest) {
      for (auto &row : rows) {
        row.erase("_newest");
        messages.push_back(std::move(row));
      }
      if (rows.size() == size_t(batch) && int(messages.size()) < limit) {
        count = int(messages.size());
        continue;
      }
      std::reverse(messages.begin(), messages.end());
      rows = std::move(messages);
      count = 0;
    }
    if (op == "status" || op == "doctor" || op == "capabilities") {
      auto &info = rows.at(0);
      info["coordinator"] = c.host.empty() ? "local" : c.host;
      info["client_revision"] = HQ_REVISION;
      info["build_match"] = info.at("revision") == HQ_REVISION ? "yes" : "no";
      if (op != "capabilities") {
        for (int skip = 0;; skip += 12) {
          auto page = c.ask("workers", {{"skip", to_string(skip)}});
          rows.insert(rows.end(), page.begin(), page.end());
          if (page.size() < 12)
            break;
        }
      }
    }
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
    if (op == "init") {
      git(".", {"config", "--local", "hq.project", c.project});
      if (!c.host.empty()) {
        fs::create_directories(route.parent_path());
        auto tmp = route.parent_path() / nonce();
        std::ofstream file(tmp);
        file << name(c.host) << "\n";
        file.close();
        require(bool(file), "cannot persist coordinator");
        fs::rename(tmp, route);
      }
      // Keep trusted checkout paths outside the repository. The generic desktop
      // adapter only accepts a project name, never a caller-supplied directory.
      auto registry = home / "checkouts";
      fs::create_directories(registry);
      auto tmp = registry / nonce();
      std::ofstream file(tmp);
      file << json(Row{{"repo", git(".", {"rev-parse", "--show-toplevel"})}});
      file.close();
      require(bool(file), "cannot persist checkout");
      fs::rename(tmp, registry / (c.project + ".json"));
    }
    if (machine && !count)
      std::cout << "[";
    for (auto &r : rows) {
      if (machine)
        std::cout << (count ? "," : "") << json(r);
      else
        print(r, op);
      ++count;
    }
    if (newest || (limit && count >= limit) || op == "status" || op == "doctor" || rows.size() < (op == "logs" ? 32u : 12u))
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
