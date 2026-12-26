#include "display.hpp"
#include <cstring>
#include <sys/stat.h>

namespace orc {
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

namespace {
// `orc COMMAND -h` asks for that command's help.
bool short_help(Options &o) {
  if (o.args.empty() || o.args.front() != "-h")
    return false;
  o.args.erase(o.args.begin());
  return true;
}
string default_name() {
  auto saved = exec({"git", "config", "--local", "--get", "orc.project"}).out;
  if (!saved.empty())
    return saved.substr(0, saved.find('\n'));
  string found = fs::path(git(".", {"rev-parse", "--show-toplevel"})).filename();
  for (auto &ch : found)
    if (!isalnum(static_cast<unsigned char>(ch)) && !strchr("_.-", ch))
      ch = '-';
  found.erase(0, found.find_first_not_of(".-"));
  return found.empty() ? "project" : found.substr(0, 80);
}
// Two folders called app are usually two projects. Two clones of one repository are one.
void check_name(const string &project) {
  std::ifstream file(home / "checkouts" / (project + ".json"));
  string line;
  if (!std::getline(file, line))
    return;
  const auto other = parse(line).at("repo");
  if (other == git(".", {"rev-parse", "--show-toplevel"}))
    return;
  auto theirs = exec({"git", "-C", other, "rev-list", "--max-parents=0", "HEAD"});
  if (!theirs.code && theirs.out.find(first_commit()) == string::npos)
    fail("name taken: " + project);
}
} // namespace

int run(Args input) {
  if (!input.empty() && input.front() == "_pane")
    return pane(input);
  if (!input.empty() && input.front() == "_oracle")
    return oracle(input);
  Options o(input);
  bool machine = o.flag("--json");
  error_context().raw = machine;
  const bool verbose = o.flag("--verbose");
  bool help = o.flag("--help") || short_help(o);
  const Style st = detect_style(verbose);
  // As before, --json or --help without a command prints the usage.
  if (o.args.empty() && (help || machine)) {
    print_help(std::cout, st, "");
    return 0;
  }
  bool local = o.flag("--local");
  string op = o.args.empty() ? "home" : o.pop();
  help = short_help(o) || help;
  auto &failure = error_context();
  failure.op = op;
  // The protocol, agents and the plugin use the longer names on the right.
  static const std::map<string, string> words{
      {"run", "assign"}, {"log", "list"}, {"output", "logs"}, {"close", "resolve"}};
  if (op == "help") {
    const bool all = o.flag("--all");
    print_help(std::cout, st, o.args.empty() ? "" : o.args.front(), all);
    return 0;
  }
  require(op == "home" || find_command(op) != nullptr, "unknown command: " + op);
  if (help) {
    print_help(std::cout, st, op);
    return 0;
  }
  if (auto word = words.find(op); word != words.end())
    op = word->second;
  const bool yes = op == "attach" && o.flag("--yes");
  const bool stat = op == "diff" && o.flag("--stat");
  if (op == "version") {
    o.done();
    if (machine)
      std::cout << json(Rows{build_info()}) << "\n";
    else
      render_version(std::cout, st);
    return 0;
  }
  if (op == "login") {
    require(env("ORC_MAIL").empty(), "agent access denied");
    const auto host = o.args.empty() ? "" : o.pop();
    o.done();
    return login(host);
  }
  Client c{o.get("--connect", env("ORC_CONNECT")),
           o.get("--project", env("ORC_PROJECT")),
           env("ORC_MAIL"),
           {}};
  bool agent = !c.token.empty();
  if (agent && op == "home") {
    print_help(std::cout, st, "");
    return 0;
  }
  if (agent)
    require(op == "thread" || op == "memo" || op == "reply" || op == "block" || op == "show" ||
                op == "list" || op == "inbox",
            "agent access denied");
  if (op == "serve") {
    if (!c.project.empty())
      project_name(c.project);
    auto w = o.get("--worker");
    if (!w.empty())
      name(w);
    if (o.flag("--mailbox")) {
      require(w.empty(), "choose one role");
      w = "#mail";
    }
    require(w.empty() || !c.project.empty(), "restricted serve needs --project");
    o.done();
    // On the server every project has its own database.
    if (!c.project.empty() && env("ORC_HOME").empty() && fs::is_directory(project_home(c.project)))
      home = project_home(c.project);
    serve(w, c.project);
    return 0;
  }
  const bool laptop = op == "init" && o.flag("--laptop");
  if (op == "init") {
    require(!exec({"git", "rev-parse", "--show-toplevel"}).code, "not a Git repository");
    require(!exec({"git", "rev-parse", "--verify", "HEAD"}).code, "no commit yet");
    if (c.project.empty())
      c.project = o.args.empty() ? default_name() : o.pop();
    failure.id = c.project;
    project_name(c.project);
    require(c.project.front() != '.' && c.project.find('@') == string::npos, "invalid name: " + c.project);
    check_name(c.project);
  }
  const bool from_repo = c.project.empty();
  if (from_repo) {
    // Read the project and route from the same config invocation. -z separates
    // entries even when an invalid value contains a newline.
    auto config = exec({"git", "config", "--local", "-z", "--get-regexp", "^orc[.]project$"});
    const bool readable = config.code == 0 || config.code == 1;
    if (!readable && op == "home") {
      render_intro(std::cout, st);
      return 0;
    }
    require(readable, "cannot read Orc configuration");
    size_t start = 0;
    while (start < config.out.size()) {
      auto end = config.out.find('\0', start);
      require(end != string::npos, "incomplete Orc configuration");
      auto entry = config.out.substr(start, end-start);
      if (entry.starts_with("orc.project\n"))
        c.project = name(entry.substr(12));
      else
        fail("missing value in Orc configuration");
      start = end+1;
    }
  }
  if (c.project.empty() && op == "home") {
    render_intro(std::cout, st);
    return 0;
  }
  require(!c.project.empty(), "this folder is not an Orc project");
  project_name(c.project);
  const bool submit = op == "assign" || op == "chat";
  if (!from_repo && (submit || op == "merge" || op == "diff" || op == "worker"))
    check_name(c.project);
  failure.project = c.project;
  // `orc` on its own is the status summary followed by common commands.
  const bool home_view = op == "home";
  if (home_view)
    op = "status";
  auto route = home / "routes" / c.project;
  // init follows the login, whatever this project used before.
  if (op == "init" && c.host.empty())
    c.host = server();
  if (local)
    c.host.clear();
  else if (!agent && c.host.empty() && fs::exists(route)) {
    std::ifstream file(route);
    string host;
    require(bool(std::getline(file, host)), "cannot read pinned coordinator");
    c.host = name(host);
  }
  const string coordinator = c.host.empty() ? "local" : c.host;
  View view;
  view.op = op;
  view.project = c.project;
  view.coordinator = coordinator;
  view.agent = agent;
  view.home = home_view;
  view.client = &c;
  if (op == "context") {
    o.done();
    Row info{{"project", c.project}, {"coordinator", coordinator}};
    if (machine)
      std::cout << json(Rows{info}) << "\n";
    else
      render(std::cout, st, view, Rows{info});
    return 0;
  }
  if (op == "worker") {
    worker(c, o);
    return 0;
  }
  const bool history = op == "list" || op == "inbox" || op == "thread";
  const auto bound = history ? o.get("--limit") : "";
  int limit = bound.empty() ? 0 : number(bound, 1, 10000);
  // A terminal shows a screenful by default. Scripts and --json still get everything.
  if (!machine && st.tty && bound.empty() && (op == "list" || op == "inbox")) {
    view.shown = op == "list" ? 20 : 15;
    limit = view.shown + 1;
  }
  const bool newest = op == "thread" && limit;
  view.prompt = op == "show" && o.flag("--prompt");
  const bool raw = op == "logs" && o.flag("--raw");
  const bool follow_long = op == "logs" && o.flag("--follow");
  const bool follow_short = op == "logs" && o.flag("-f");
  const bool follow = follow_long || follow_short;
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
  if (submit) {
    p["agent"] = o.get("--agent", op == "chat" ? "claude" : "default");
    p["model"] = o.get("--model");
    p["machine"] = o.get("--machine");
    p["request_id"] = o.get("--request-id");
    p["tags"] = o.get("--requires");
    p["private"] = o.flag("--private") ? "1" : "0";
    const auto base = o.get("--base", "HEAD");
    if (op != "chat")
      p["prompt"] = body();
    const auto found = exec({"git", "rev-parse", "--verify", "--quiet", "--end-of-options", base + "^{commit}"});
    require(!found.code, "invalid base: " + base);
    p["base"] = found.out.substr(0, found.out.find('\n'));
    if (!machine && !exec({"git", "--no-optional-locks", "status", "--porcelain"}).out.empty())
      view.note = "Your changes that are not committed are not part of this job.";
  } else if (op == "inbox")
    p["all"] = o.flag("--all") ? "1" : "0";
  else if (op == "init") {
    auto root = git(".", {"rev-parse", "--show-toplevel"});
    require(fs::weakly_canonical(home) != root &&
                !fs::weakly_canonical(home).string().starts_with(root + "/"),
            "ORC_HOME inside repository");
  } else if (op != "list" && op != "workers" && op != "status" && op != "doctor" && op != "capabilities") {
    bool target = op == "show" && !o.args.empty();
    if (op == "reply" && !agent)
      p["request_id"] = o.get("--request-id");
    if (op == "reply")
      target = o.args.size() + o.cmd.size() > 1;
    if (!agent || target) {
      p["id"] = o.pop();
      failure.id = p["id"];
    }
    if (op == "logs") {
      p["run"] = o.get("--run");
      p["tail"] = o.get("--tail");
      p["after"] = "0";
      failure.run = p["run"];
    }
    if (op == "send" || op == "memo" || op == "reply" || op == "block" || op == "resume" ||
        op == "resolve")
      p["body"] = op == "resolve" && o.args.empty() && o.cmd.empty() ? "Closed" : body();
  }
  o.done();
  require(o.cmd.empty(), "unexpected command");
  if (op == "init" && hosted(c))
    host_project(c.project);
  if (op == "diff" || op == "merge") {
    require(!machine, op + " has no --json");
    const auto task = c.ask("show", p).at(0);
    if (op == "diff")
      return diff(c, task, stat);
    std::cout << merge(c, task, title_of(task.at("prompt"), true)) << '\n';
    return 0;
  }
  // One word for people: answer a job that waits, leave a note on one that works, or go
  // on with one that has ended.
  string reply, from; // what became of it, for --json
  if (op == "reply" && !agent) {
    const auto task = c.ask("show", {{"id", p["id"]}}).at(0);
    const auto &status = task.at("status");
    const bool waits = status == "blocked";
    if (waits || status == "queued" || status == "running" || status == "stopping") {
      op = waits && task.at("run_status") == "running" ? "resume" : "send";
      reply = op == "resume" ? "answered" : "noted";
      if (waits && op == "send")
        view.note = "Its run has ended. Start it again with: orc retry " + p["id"];
    } else {
      op = "assign";
      reply = "started";
      if (!from_repo)
        check_name(c.project);
      require(p["body"].find_first_not_of(" \t\r\n") != string::npos, "empty message");
      auto next = follow_up(c, task, p["body"]);
      next["request_id"] = p["request_id"];
      from = next["branch"];
      next.erase("branch");
      view.note = "It continues job " + p["id"] + (from.empty() ? "." : ", from its changes. Merging it takes both.");
      p = next;
    }
    view.op = op;
  }
  if ((op == "assign" || op == "chat") && hosted(c))
    send_commit(c.project, p["base"]);
  if (op == "resolve" && !machine) {
    if (auto left = unmerged(c.ask("show", p).at(0)); !left.empty())
      view.note = left;
  }
  if (op == "chat" && !machine) {
    const auto created = c.ask("chat", p).at(0);
    const auto id = to_string(number(created.at("id")));
    std::cout << "Chat " << id << ". Reconnect with orc attach " << id << ". Detach with Ctrl-b d.\n";
    if (created.contains("warning"))
      std::cout << "Chat queued. No worker started yet.\n";
    if (!view.note.empty())
      std::cout << view.note << '\n';
    std::cout.flush();
    if (!st.tty)
      return 0;
    p = {{"id", id}};
    op = "attach";
  }
  if (op == "attach") {
    auto task = c.ask("show", p).at(0);
    if (task["policy"] == "chat") {
      if (task["status"] == "queued" && st.tty)
        std::cout << "Waiting for a worker..." << std::endl;
      // A polling worker may be asleep. Bound the wait if all slots are busy.
      for (int i = 0; task["status"] == "queued" && i < 20; ++i) {
        std::this_thread::sleep_for(i < 4 ? 250ms : 1s);
        task = c.ask("show", p).at(0);
      }
      require(task["status"] != "queued", "chat queued, check orc workers and retry orc attach " + p["id"]);
    }
    return attach(c, task, yes, false);
  }
  if (op == "watch") {
    // A live terminal, read-only. Other jobs have only their log to watch.
    const auto task = c.ask("show", p).at(0);
    if (task.at("run_status") == "running" && task.at("interactive") == "1")
      return attach(c, task, false, true);
  }
  if (follow || op == "watch") {
    require(!machine, "--follow cannot be combined with --json");
    require(p["tail"].empty(), "--follow prints the whole output, so leave out --tail");
    follow_logs(c, st, p, raw || !st.tty);
    return 0;
  }
  // Logs on a terminal are cleaned. Piped logs stay byte for byte.
  const bool readable = op == "logs" && !machine && !raw && st.tty;
  string log;
  Rows shown;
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
    if (!reply.empty()) {
      rows.at(0)["reply"] = reply;
      rows.at(0)["from"] = from;
    }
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
      info["coordinator"] = coordinator;
      info["client_revision"] = ORC_REVISION;
      info["build_match"] = info.at("revision") == ORC_REVISION ? "yes" : "no";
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
      auto grace = std::chrono::steady_clock::now();
      for (;;) {
        std::this_thread::sleep_for(200ms);
        string state;
        try {
          state = c.ask("show").at(0).at("status");
        } catch (const Offline &) {
          // The question is saved. After an outage the worker reports in first.
          grace = std::chrono::steady_clock::now() + 60s;
          std::this_thread::sleep_for(2s);
          continue;
        } catch (const Superseded &) {
          if (std::chrono::steady_clock::now() >= grace)
            throw;
          std::this_thread::sleep_for(1s);
          continue;
        }
        if (state == "running")
          break;
        require(state == "blocked", "assignment interrupted before approval");
      }
    }
    if (op == "init") {
      git(".", {"config", "--local", "orc.project", c.project});
      if (c.host.empty())
        fs::remove(route);
      else {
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
      // Never touch services for a database that is not the usual one.
      if (env("ORC_HOME").empty() && (c.host.empty() || laptop))
        view.shown = work_here(c.project, c.host) ? 1 : 2;
    }
    if (machine && !count)
      std::cout << "[";
    for (auto &r : rows) {
      if (machine)
        std::cout << (count ? "," : "") << json(r);
      else if (op == "logs") {
        auto bytes = decode(r.at("chunk"));
        std::cout << (readable ? plain_lines(log, bytes) : bytes);
      } else
        shown.push_back(r);
      ++count;
    }
    if (newest || (limit && count >= limit) || op == "status" || op == "doctor" || rows.size() < (op == "logs" ? 32u : 12u))
      break;
    if (op == "logs") {
      p["after"] = rows.back()["id"];
      p["run"] = rows.back().at("run");
    }
  }
  if (machine) {
    std::cout << "]\n";
    return 0;
  }
  if (op == "logs") {
    if (readable && !log.empty())
      std::cout << plain_lines(log, "\n");
    else if (readable && !count)
      std::cout << "No output yet.\n";
    return 0;
  }
  if (view.shown && int(shown.size()) > view.shown) {
    view.more = true;
    shown.resize(size_t(view.shown));
  }
  view.all = p["all"] == "1";
  view.request = p;
  render(std::cout, st, view, shown);
  return 0;
}
} // namespace orc
int main(int argc, char **argv) {
  using namespace orc;
  try {
    std::ios::sync_with_stdio(false);
    std::cin.tie(nullptr);
    umask(0077);
    exe = fs::read_symlink("/proc/self/exe");
    home = fs::absolute(env("ORC_HOME", env("HOME") + "/.local/state/orc"));
    return run(Args(argv + 1, argv + argc));
  } catch (const std::exception &e) {
    std::cout.flush();
    try {
      std::cerr << error_text(e.what());
    } catch (...) {
      std::cerr << "orc: " << e.what() << "\n";
    }
    return 1;
  }
}
