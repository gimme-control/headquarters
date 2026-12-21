#include "hq.hpp"
#include <condition_variable>
#include <csignal>
#include <unistd.h>

namespace hq {
namespace {
using Clock = std::chrono::steady_clock;
std::atomic_bool quitting = false;
std::mutex integration;
struct Config {
  Client client;
  Row claim;
  Args cmd, check;
  string mailbox, target;
  bool interactive, merge, github;
};

Args tmux(const string &label, Args args) {
  Args cmd{"tmux", "-L", label, "-f", "/dev/null"};
  cmd.insert(cmd.end(), args.begin(), args.end());
  return cmd;
}

struct Attempt {
  const Config &cfg;
  Row job;
  Client lease;
  fs::path dir, tree, log;
  std::atomic_bool cancelled = false;
  std::atomic_bool blocked = false;
  std::mutex control;
  std::unique_ptr<Process> child;
  bool uncertain = false;
  size_t offset = 0;
  string state = "failed", detail;
  Attempt(const Config &c, Row row)
      : cfg(c), job(std::move(row)), lease(c.client), dir(home / "runs" / job.at("session")),
        tree(dir / "work"), log(dir / "output") {
    lease.token = job.at("token");
    lease.worker = c.claim.at("worker");
  }
  string beat(Row data = {}) {
    auto status = lease.ask("beat", std::move(data)).at(0).at("status");
    if (status == "stopping")
      cancelled = true;
    return status;
  }
  void upload(bool drain = true) {
    std::ifstream f(log, std::ios::binary);
    if (!f)
      return;
    f.seekg(offset);
    auto end = fs::file_size(log);
    if (offset >= end)
      return;
    string buf(log_batch, 0);
    auto deadline = Clock::now() + 200ms;
    while (offset < end && f.read(buf.data(), buf.size()).gcount()) {
      size_t n = f.gcount();
      // The server may commit before the connection fails. Never resend on unwind.
      uncertain = true;
      beat({{"offset", to_string(offset)}, {"chunk", hex(buf.substr(0, n))}});
      uncertain = false;
      offset += n;
      if (cancelled || quitting || (!drain && (blocked || Clock::now() >= deadline)))
        break;
    }
  }
  bool stop() const { return cancelled || quitting; }
  // Only ordered control replies may change pause state. Upload replies
  // can arrive out of order and must never clear a human hold.
  bool refresh() {
    std::lock_guard lock(control);
    auto status = beat();
    bool pause = status == "blocked";
    if (pause != blocked && !stop()) {
      if (child)
        child->pause(pause);
      if (cfg.interactive) {
        if (pause)
          require(bool(std::ofstream(dir / "paused")), "cannot pause terminal");
        else
          fs::remove(dir / "paused");
      }
      blocked = pause;
    }
    return status == "running";
  }
  bool ready() {
    while (!stop()) {
      if (refresh())
        return !stop();
      if (!blocked)
        return false;
      std::this_thread::sleep_for(500ms);
    }
    return false;
  }
  int command(Args args, bool tty, fs::path output) {
    Environment vars{{"HQ_BIN", exe},
                     {"HQ_HOME", home},
                     {"HQ_ID", job["id"]},
                     {"HQ_AGENT", job["agent"]},
                     {"HQ_BRANCH", job["branch"]},
                     {"HQ_PROJECT", lease.project},
                     {"HQ_MAIL", job["mail"]},
                     {"HQ_CONNECT", cfg.mailbox},
                     {"HQ_PROMPT", job["prompt"]},
                     {"HQ_RUN", job["run"]}};

    string label = job["session"];
    struct Session {
      Attempt &run;
      string label;
      ~Session() {
        {
          std::lock_guard lock(run.control);
          run.child.reset();
        }
        if (label.empty())
          return;
        try {
          // Let the pane supervisor reap even a stopped foreground job.
          std::ofstream(run.dir / "stop").put('1');
          for (int i = 0; i < 50 && !fs::exists(run.dir / "done"); ++i)
            std::this_thread::sleep_for(10ms);
          exec(tmux(label, {"kill-server"}));
        } catch (...) {
        }
      }
    } session{*this, {}};
    if (tty) {
      // Start recording before releasing the real process on its PTY.
      std::ofstream argv(dir / "argv", std::ios::binary);
      for (auto &a : args)
        argv << a << '\0';
      argv.close();
      require(bool(argv), "cannot save arguments");
      vars["HQ_OUTPUT"] = output;
      Process start(tmux(label, {"new-session", "-d", "-s", label, "-x", "120", "-y", "40", exe,
                                 "_pane", dir, ";", "set-option", "-w", "remain-on-exit", "on"}),
                    tree, vars, dir / "tmux");
      require(start.wait() == 0, "tmux startup failed");
      session.label = label;
      require(!exec(tmux(label, {"pipe-pane", "-t", "=" + label + ":0.0", "cat > \"$HQ_OUTPUT\""}))
                   .code,
              "tmux recording failed");
      std::ofstream(dir / "ready").put('1');
    } else {
      std::lock_guard lock(control);
      if (stop())
        return 130;
      child = std::make_unique<Process>(args, tree, vars, output);
      if (blocked)
        child->pause(true);
    }
    auto next = Clock::now();
    auto delay = 5ms;
    while (!stop()) {
      if (!tty) {
        std::lock_guard lock(control);
        if (auto rc = child->poll()) {
          child.reset();
          return *rc;
        }
      } else if (fs::exists(dir / "done")) {
        int code = -1;
        std::ifstream(dir / "done") >> code;
        if (code >= 0) {
          // Let pipe-pane drain the last PTY bytes before destroying its server.
          for (int i = 0; i < 100 && !stop(); ++i) {
            if (checked(tmux(label, {"display-message", "-p", "#{pane_pipe}"})) == "0")
              break;
            std::this_thread::sleep_for(10ms);
          }
          return code;
        }
      }
      if (Clock::now() >= next) {
        upload(false);
        if (tty && checked(tmux(label, {"display-message", "-p", "#{pane_dead}"})) == "1" &&
            !fs::exists(dir / "done"))
          fail("terminal disappeared");
        next = Clock::now() + 1s;
      }
      std::this_thread::sleep_for(delay);
      delay = std::min(delay * 2, 100ms);
    }
    return 130;
  }
  // Start from the newest commit on GitHub's default branch. This moves no local
  // refs, so jobs that start together cannot collide.
  void update() {
    auto head = git(".", {"ls-remote", "--exit-code", "origin", "HEAD"});
    auto commit = head.substr(0, head.find('\t'));
    git(".", {"fetch", "-q", "--no-write-fetch-head", "origin", commit});
    beat({{"base", commit}});
    job["base"] = commit;
  }
  void execute() {
    if (cfg.github)
      update();
    require(!exec({"git", "cat-file", "-e", job["base"] + "^{commit}"}).code,
            "missing base " + job["base"] + ", fetch on worker before retry");
    git(".", {"worktree", "add", "-q", "-b", job["branch"], tree, job["base"]});
    auto g = [&](Args a) { return git(tree, a); };
    auto clean = [&](fs::path path) {
      return git(path, {"status", "--porcelain", "--untracked-files=all"}).empty();
    };
    require(clean(tree), "new worktree dirty");
    if (!ready())
      return;
    auto args = cfg.cmd;
    for (auto &a : args)
      if (a == "{prompt}")
        a = job["prompt"];
    int rc = command(args, cfg.interactive, log);
    upload();
    detail = "exit " + to_string(rc);
    if (rc || stop())
      return;
    if (!ready())
      return;
    state = "review";
    require(g({"symbolic-ref", "HEAD"}) == "refs/heads/" + job["branch"],
            "assignment branch changed");
    if (!clean(tree)) {
      g({"add", "-A", "--", "."});
      g({"commit", "-q", "-m", "HQ assignment " + job["id"]});
    }
    auto candidate = g({"rev-parse", "HEAD"});
    if (candidate == job["base"]) {
      state = "completed";
      return;
    }
    detail = "changes retained for review";
    if (cfg.github) {
      // Only ever this job's own branch, and never forced.
      auto ref = "refs/heads/" + job["branch"];
      require(ref.starts_with("refs/heads/hq/hq-"), "invalid branch");
      if (!ready())
        return;
      if (exec({"git", "push", "-q", "origin", candidate + ":" + ref}).code)
        detail = "push failed, changes retained for review";
      else
        detail = "pushed " + job["branch"] + " for review";
    }
    if (!cfg.merge || !ready())
      return;
    require(!cfg.check.empty(), "no check configured");
    require(clean(tree), "dirty candidate");
    require(g({"merge-base", job["base"], candidate}) == job["base"], "not a fast-forward");
    require(command(cfg.check, false, dir / "check") == 0, "check failed, see check log");
    std::lock_guard lock(integration);
    require(clean(tree) && g({"rev-parse", "HEAD"}) == candidate, "candidate changed during check");
    require(git(".", {"symbolic-ref", "HEAD"}) == cfg.target &&
                git(".", {"rev-parse", "HEAD"}) == job["base"],
            "target moved");
    require(clean("."), "target dirty");
    require(!stop() && beat() == "running", "integration not authorized");
    git(".", {"merge", "--ff-only", "--no-overwrite-ignore", candidate});
    require(git(".", {"rev-parse", "HEAD"}) == candidate, "verify target manually");
    state = "completed";
    detail = "integrated " + candidate;
  }
  void run() {
    fs::create_directories(dir);
    std::jthread monitor([&](std::stop_token token) {
      std::mutex mutex;
      std::unique_lock lock(mutex);
      std::condition_variable_any wake;
      while (!token.stop_requested()) {
        wake.wait_for(lock, token, lease.host.empty() ? 1s : 4s, [] { return false; });
        if (token.stop_requested())
          return;
        try {
          refresh();
        } catch (...) {
          cancelled = true;
          return;
        }
      }
    });
    try {
      execute();
    } catch (const std::exception &e) {
      if (uncertain)
        throw;
      detail = e.what();
    }
    monitor.request_stop();
    monitor.join();
    if (stop()) {
      state = "stopped";
      detail = "worker interrupted or stop requested";
    }
    upload();
    lease.ask("finish", {{"status", state},
                         {"detail", detail + " on " + lease.worker + " in " + dir.string()}});
  }
};
} // namespace
int pane(Args input) {
  require(input.size() == 2 && !env("HQ_MAIL").empty(), "invalid pane");
  fs::path dir = input[1];
  for (int i = 0; !fs::exists(dir / "ready"); ++i) {
    require(i < 1000, "startup timeout");
    std::this_thread::sleep_for(20ms);
  }
  Args args;
  string a;
  std::ifstream f(dir / "argv", std::ios::binary);
  while (std::getline(f, a, '\0'))
    args.push_back(a);
  int rc = 127;
  try {
    // tmux resumes a stopped pane leader. Supervise a separate foreground
    // group here so only its unreaped parent ever signals that group.
    std::signal(SIGHUP, [](int) { quitting = true; });
    auto stopped = [&] { return quitting || fs::exists(dir / "stop"); };
    while (!stopped() && fs::exists(dir / "paused"))
      std::this_thread::sleep_for(30ms);
    if (stopped())
      return 130;
    Process job(args, fs::current_path(), {}, {}, {}, true, true, -1, true);
    bool paused = false;
    rc = 130;
    while (!stopped()) {
      if (auto code = job.poll()) {
        rc = *code;
        break;
      }
      bool requested = fs::exists(dir / "paused");
      if (requested != paused) {
        job.pause(requested);
        paused = requested;
      }
      std::this_thread::sleep_for(30ms);
    }
  } catch (const std::exception &e) {
    std::cerr << e.what() << std::endl;
  }
  std::ofstream(dir / "done.tmp") << rc;
  fs::rename(dir / "done.tmp", dir / "done");
  return rc;
}
int attach(const Row &r) {
  require(r.at("run_status") == "running", "no live run");
  require(r.at("interactive") == "1", "headless run");
  auto label = name(r.at("session"));
  Args cmd{"tmux", "-L", label, "attach-session", "-t", "=" + label};
  if (!r.at("host").empty() && env("HQ_ATTACH") != "local") {
    auto alias = env("HQ_ATTACH");
    require(alias == r.at("worker") + "=" + r.at("host"),
            "remote attach requires trusted HQ_ATTACH=WORKER=ALIAS");
    cmd.insert(cmd.begin(), {"ssh", "-tt", name(r.at("host"))});
  }
  return terminal(cmd);
}
void worker(Client c, Options o) {
  bool once = o.flag("--once");
  // Keep going until nothing is queued, then exit.
  bool drain = o.flag("--drain");
  int slots = number(o.get("--concurrency", "1"), 1, 128);
  Config cfg{};
  cfg.client = c;
  cfg.cmd = o.cmd;
  cfg.merge = o.flag("--auto-merge");
  cfg.github = o.flag("--github");
  cfg.interactive = o.flag("--interactive");
  cfg.mailbox = o.get("--mailbox");
  require(!cfg.github || (!cfg.merge && c.host.empty()), "--github needs a local worker without --auto-merge");
  if (!c.host.empty()) {
    require(!cfg.merge, "remote integration requires local review");
    require(!cfg.mailbox.empty(), "remote worker requires --mailbox SSH_ALIAS");
    name(cfg.mailbox);
  }
  cfg.claim = {{"worker", name(o.get("--name", "local"))},
               {"agent", o.get("--agent", "default")},
               {"tags", o.get("--tags")},
               {"slots", to_string(slots)},
               {"interactive", cfg.interactive ? "1" : "0"},
               {"host", o.get("--host")}};
  auto check = o.get("--check");
  if (!check.empty()) {
    cfg.check.push_back(check);
    while (std::find(o.args.begin(), o.args.end(), "--check-arg") != o.args.end())
      cfg.check.push_back(o.get("--check-arg"));
  }
  o.done();
  require(!cfg.cmd.empty(), "expected -- PROGRAM ARGS");
  auto root = git(".", {"rev-parse", "--show-toplevel"});
  fs::current_path(root);
  require(fs::weakly_canonical(home) != root &&
              !fs::weakly_canonical(home).string().starts_with(root + "/"),
          "HQ_HOME inside repository");
  if (cfg.merge)
    cfg.target = git(".", {"symbolic-ref", "HEAD"});
  std::signal(SIGINT, [](int) { quitting = true; });
  std::signal(SIGTERM, [](int) { quitting = true; });
  std::atomic_bool errors = false;
  std::vector<std::jthread> pool;
  for (int i = 0; i < slots; ++i)
    pool.emplace_back([&] {
      while (!quitting) {
        try {
          auto jobs = c.ask("claim", cfg.claim);
          if (!jobs.empty()) {
            Attempt(cfg, jobs.front()).run();
            if (!once)
              continue;
          }
        } catch (const std::exception &e) {
          std::cerr << "worker: " << e.what() << '\n';
          errors = true;
        }
        if (once || drain)
          return;
        for (int j = 0; j < 20 && !quitting; ++j)
          std::this_thread::sleep_for(100ms);
      }
    });
  pool.clear();
  require(!errors, "worker request failed");
}
} // namespace hq
