#include "hq.hpp"
#include <condition_variable>
#include <csignal>
#include <unistd.h>
#include <fcntl.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <poll.h>
#include <cerrno>

namespace hq {
namespace {
using Clock = std::chrono::steady_clock;
std::atomic_bool quitting = false;
std::mutex integration;
// All polling processes sharing HQ_HOME compete for these local reservations.
// The kernel drops a reservation on exit, including an unclean shutdown.
struct Reservation {
  int fd = -1;
  ~Reservation() { if (fd >= 0) close(fd); }
  bool acquire(const string &prefix, int count) {
    if (!count)
      return true;
    fs::create_directories(home / "capacity");
    for (int i = 0; i < count; ++i) {
      auto file = home / "capacity" / (prefix + to_string(i));
      fd = open(file.c_str(), O_CREAT | O_RDWR | O_NOFOLLOW | O_CLOEXEC, 0600);
      require(fd >= 0, "cannot open capacity lock");
      if (!flock(fd, LOCK_EX | LOCK_NB))
        return true;
      require(errno == EWOULDBLOCK, "cannot reserve slot");
      close(fd);
      fd = -1;
    }
    return false;
  }
};

bool resources_available(int memory, int disk, int load) {
  if (disk && fs::space(home).available / 1048576 < unsigned(disk))
    return false;
  if (memory) {
    std::ifstream in("/proc/meminfo");
    string key, unit;
    size_t kb;
    bool enough = false;
    while (in >> key >> kb >> unit)
      if (key == "MemAvailable:") {
        enough = kb / 1024 >= unsigned(memory);
        break;
      }
    if (!enough)
      return false;
  }
  double current;
  return !load || (getloadavg(&current, 1) == 1 && current < load);
}

struct Config {
  Client client;
  Row claim;
  Args cmd, check;
  string mailbox, target;
  string finish;
  bool interactive, merge, github;
  int timeout, log_limit, grace;
};

// Drain excess output instead of closing the stream and killing the job
// with SIGPIPE. Both direct children and tmux pipe-pane write to this FIFO.
class Capture {
  fs::path fifo;
  int fd = -1;
  std::jthread reader;
  std::ofstream file;
  size_t remaining;
  std::atomic_bool failed = false;

  void drain(std::stop_token stop) {
    bool marked = false;
    char buf[32768];
    pollfd source{fd, POLLIN, 0};
    while (true) {
      auto n = read(fd, buf, sizeof(buf));
      if (n < 0 && errno == EINTR)
        continue;
      if (n < 0 && errno == EAGAIN) {
        if (stop.stop_requested())
          return;
        poll(&source, 1, 20);
        continue;
      }
      if (n <= 0) {
        failed = true;
        return;
      }
      if (marked)
        continue;
      const auto keep = std::min(remaining, size_t(n));
      file.write(buf, keep);
      remaining -= keep;
      if (keep < size_t(n)) {
        file << "\n[HQ: output truncated at configured byte limit]\n";
        marked = true;
      }
      file.flush();
      if (!file)
        failed = true;
    }
  }

public:
  Capture(fs::path &output, int limit) : remaining(limit) {
    if (!limit)
      return;
    file.open(output, std::ios::binary);
    require(bool(file), "cannot create log");
    fifo = output.string() + ".fifo";
    require(mkfifo(fifo.c_str(), 0600) == 0, "cannot create log pipe");
    fd = open(fifo.c_str(), O_RDWR | O_NONBLOCK | O_CLOEXEC | O_NOFOLLOW);
    if (fd < 0) {
      unlink(fifo.c_str());
      fail("cannot open log pipe");
    }
    try {
      output = fifo;
      reader = std::jthread([this](std::stop_token stop) { drain(stop); });
    } catch (...) {
      close(fd);
      unlink(fifo.c_str());
      throw;
    }
  }
  void finish() {
    if (reader.joinable()) {
      reader.request_stop();
      reader.join();
      close(fd);
      unlink(fifo.c_str());
    }
  }
  void check() const { require(!failed, "log capture failed"); }
  ~Capture() { finish(); }
};

Args tmux(const string &label, Args args) {
  Args cmd{"tmux", "-L", label, "-f", "/dev/null"};
  cmd.insert(cmd.end(), args.begin(), args.end());
  return cmd;
}

enum class Outcome { Failed, Review, Completed, Stopped };
string status_name(Outcome s) {
  switch (s) {
    case Outcome::Failed: return "failed";
    case Outcome::Review: return "review";
    case Outcome::Completed: return "completed";
    case Outcome::Stopped: return "stopped";
  }
  fail("unknown outcome");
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
  std::atomic_bool timed_out = false, disconnected = false;
  size_t offset = 0;
  Outcome state = Outcome::Failed;
  string detail;
  std::unique_ptr<Turns> turns;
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
      // Keep a partial credential for the next read, even across upload calls.
      for (auto key : {"mail", "token"}) {
        const auto &secret = job.at(key);
        require(!secret.empty(), "missing credential");
        for (size_t pos = 0; (pos = buf.find(secret, pos)) != string::npos &&
             pos + secret.size() <= n; pos += secret.size())
          buf.replace(pos, secret.size(), secret.size(), '*');
        if (!drain || offset + n < end) {
          for (auto len = std::min(n, secret.size()-1); len; --len)
            if (!buf.compare(n-len, len, secret, 0, len)) {
              n -= len;
              break;
            }
        }
      }
      if (!n)
        break;
      // The server may commit before the connection fails. Never resend on unwind.
      uncertain = true;
      beat({{"offset", to_string(offset)}, {"chunk", hex(buf.substr(0, n))}});
      uncertain = false;
      offset += n;
      if (n < size_t(f.gcount())) {
        f.clear();
        f.seekg(offset);
      }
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
    Capture capture(output, cfg.log_limit);
    int rc = supervise_command(args, tty, output, capture);
    capture.finish();
    capture.check();
    return rc;
  }
  Screen screen(const string &label) {
    Screen s;
    // An empty last-attached time means nobody has ever looked.
    std::istringstream in(checked(tmux(label, {"display-message", "-p",
        "#{pane_dead} #{session_attached} #{pane_pid} #{window_activity} #{session_last_attached}"})));
    int clients = 0;
    in >> s.dead >> clients >> s.pid >> s.activity >> s.last_attached;
    s.attached = clients > 0;
    return s;
  }
  // Ask the agent to exit, then let the pane supervisor clean up its group.
  void close_session() {
    std::ofstream(dir / "finish").put('1');
    for (int i = 0; i < 160 && !stop() && !fs::exists(dir / "done"); ++i)
      std::this_thread::sleep_for(50ms);
  }
  int supervise_command(const Args &args, bool tty, const fs::path &output, const Capture &capture) {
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
    auto argv = args;
    if (tty && turns)
      turns->prepare(argv, vars);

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
      std::ofstream file(dir / "argv", std::ios::binary);
      for (auto &a : argv)
        file << a << '\0';
      file.close();
      require(bool(file), "cannot save arguments");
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
    std::time_t visited = 0;
    while (!stop()) {
      capture.check();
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
        if (tty) {
          auto view = screen(label);
          if (view.dead && !fs::exists(dir / "done"))
            fail("terminal disappeared");
          if (turns) {
            turns->poll();
            auto free = [&] {
              visited = std::max(visited, view.attached ? std::time(nullptr) : view.last_attached);
              return !blocked && !fs::exists(dir / "done") && turns->finished(view, visited) &&
                     (!visited || std::time(nullptr) - visited >= cfg.grace);
            };
            // Look again after asking the coordinator, which can take seconds.
            if (free() && refresh() && !stop()) {
              view = screen(label);
              turns->poll();
              if (free()) {
                close_session();
                return stop() ? 130 : 0;
              }
            }
          }
        }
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
    if (cfg.github && job["policy"] != "submitted")
      update();
    else if (cfg.github)
      git(".", {"fetch", "-q", "--no-write-fetch-head", "origin", job.at("base")});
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
      else if (a == "--prompt={prompt}")
        a = "--prompt=" + job["prompt"];
    if (!cfg.finish.empty())
      turns = std::make_unique<Turns>(cfg.finish, dir, job["prompt"]);
    int rc = command(args, cfg.interactive, log);
    upload();
    if (turns) {
      turns->poll();
      if (!stop() && !(detail = turns->failure()).empty())
        return;
    }
    detail = "exit " + to_string(rc);
    if (rc || stop()) {
      if (rc && !stop()) {
        std::ifstream output(log, std::ios::binary);
        if (output) {
          auto size = fs::file_size(log);
          output.seekg(size > 8192 ? size - 8192 : 0);
          string tail((std::istreambuf_iterator<char>(output)), {});
          if (tail.find("429 Too Many Requests") != string::npos ||
              tail.find("rate_limit_exceeded") != string::npos)
            detail += ": provider rate limit, wait before retry";
          else if (tail.find("401 Unauthorized") != string::npos ||
                   tail.find("invalid_api_key") != string::npos)
            detail += ": provider authentication failed, check credentials before retry";
        }
      }
      return;
    }
    if (!ready())
      return;
    detail = "prepare commit";
    require(g({"symbolic-ref", "HEAD"}) == "refs/heads/" + job["branch"],
            "assignment branch changed");
    if (!clean(tree)) {
      g({"add", "-A", "--", "."});
      g({"commit", "-q", "-m", "HQ assignment " + job["id"]});
    }
    auto candidate = g({"rev-parse", "HEAD"});
    // Never complete or merge past what looks like a question to the user.
    const bool question = turns && turns->question();
    if (candidate == job["base"]) {
      detail = question ? "ended with a question, no changes" : "exit 0";
      state = question ? Outcome::Review : Outcome::Completed;
      return;
    }
    state = Outcome::Review;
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
    if (question)
      detail = "ended with a question, " + detail;
    if (question || !cfg.merge || !ready())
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
    state = Outcome::Completed;
    detail = "integrated " + candidate;
  }
  // Commit what an unfinished job left behind. The program is already gone, so
  // this must work without its cooperation and despite a cancelled run.
  void preserve(const string &why) {
    if (!fs::exists(tree / ".git"))
      return;
    std::atomic_bool expired = false;
    std::jthread timer([&](std::stop_token token) {
      std::mutex mutex;
      std::unique_lock lock(mutex);
      std::condition_variable_any().wait_for(lock, token, 20s, [] { return false; });
      expired = !token.stop_requested();
    });
    struct Guard {
      const std::atomic_bool *old = cancel_git;
      ~Guard() { cancel_git = old; }
    } guard;
    cancel_git = &expired;
    try {
      require(git(tree, {"rev-parse", "--symbolic-full-name", "HEAD"}) == "refs/heads/" + job["branch"],
              "the agent switched branches");
      if (!git(tree, {"status", "--porcelain", "--untracked-files=all"}).empty()) {
        // A killed Git process leaves its lock behind.
        fs::remove(tree / git(tree, {"rev-parse", "--git-path", "index.lock"}));
        // Repository hooks and signing prompts must not block a rescue commit.
        git(tree, {"-c", "core.hooksPath=/dev/null", "add", "-A", "--", "."});
        git(tree, {"-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", "commit", "-q",
                   "-m", "HQ assignment " + job["id"] + " " + why + ", INCOMPLETE work"});
      }
      if (git(tree, {"rev-parse", "HEAD"}) != job["base"])
        detail += ", INCOMPLETE work committed to " + job["branch"];
    } catch (const std::exception &e) {
      detail += string(", work NOT committed and left in the worktree: ") + e.what();
    }
  }
  // The agent's last message becomes the memo, word for word, unless it wrote one.
  void report() {
    if (!turns || !turns->done || disconnected ||
        turns->message.find_first_not_of(" \t\r\n") == string::npos)
      return;
    auto body = turns->message;
    if (body.size() > 60000) {
      size_t end = 60000;
      while (end && (body[end] & 0xC0) == 0x80)
        --end;
      body = body.substr(0, end) + "\n[HQ: message truncated]";
    }
    try {
      std::ofstream(dir / "memo", std::ios::binary) << turns->message;
      Client mail{cfg.mailbox, lease.project, job["mail"], {}};
      if (mail.ask("show").at(0).at("memo").empty())
        mail.ask("memo", {{"body", body}});
    } catch (const std::exception &e) {
      detail += string(", memo not sent (") + e.what() + "), see the memo file";
    }
  }
  void run() {
    fs::create_directories(dir);
    const auto deadline = Clock::now() + std::chrono::seconds(cfg.timeout);
    std::jthread monitor([&](std::stop_token token) {
      std::mutex mutex;
      std::unique_lock lock(mutex);
      std::condition_variable_any wake;
      while (!token.stop_requested()) {
        auto next = Clock::now() + (lease.host.empty() ? 1s : 4s);
        wake.wait_until(lock, token, cfg.timeout ? std::min(deadline, next) : next, [] { return false; });
        if (token.stop_requested())
          return;
        if (quitting) {
          cancelled = true;
          return;
        }
        if (cfg.timeout && Clock::now() >= deadline) {
          timed_out = true;
          cancelled = true;
          return;
        }
        try {
          refresh();
        } catch (...) {
          disconnected = true;
          cancelled = true;
          return;
        }
      }
    });
    try {
      struct Guard {
        explicit Guard(const std::atomic_bool &flag) { cancel_git = &flag; }
        ~Guard() { cancel_git = nullptr; }
      } guard(cancelled);
      execute();
    } catch (const std::exception &e) {
      if (uncertain) {
        preserve("lost");
        throw;
      }
      detail = detail.empty() ? e.what() : detail + ": " + e.what();
    }
    monitor.request_stop();
    monitor.join();
    if (timed_out || disconnected) {
      state = Outcome::Failed;
      detail = timed_out ? "job timeout after " + to_string(cfg.timeout) + " seconds"
                         : "heartbeat failed, inspect worktree before retry";
    } else if (stop()) {
      state = Outcome::Stopped;
      detail = "worker interrupted or stop requested";
    }
    if (state == Outcome::Failed || state == Outcome::Stopped)
      preserve(status_name(state));
    report();
    upload();
    detail += " on " + lease.worker + " in " + dir.string();
    if (turns && !turns->reopen().empty())
      detail += ", reopen in work/ with: " + turns->reopen();
    lease.ask("finish", {{"status", status_name(state)}, {"detail", detail}});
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
    // HQ saw the agent finish. Allow it a moment to exit by itself.
    std::optional<Clock::time_point> closing;
    while (!stopped()) {
      if (!closing && fs::exists(dir / "finish")) {
        job.terminate();
        closing = Clock::now() + 5s;
      }
      if (closing && Clock::now() >= *closing)
        break;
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
  const int limit = number(o.get("--machine-slots", env("HQ_MACHINE_SLOTS", "0")), 0, 128);
  const int gpu = number(o.get("--gpu-slots", env("HQ_GPU_SLOTS", "0")), 0, 128);
  const int memory = number(env("HQ_MIN_FREE_MIB", "0"), 0);
  const int disk = number(env("HQ_MIN_DISK_MIB", "0"), 0);
  const int load = number(env("HQ_MAX_LOAD", "0"), 0);
  Config cfg{};
  cfg.client = c;
  cfg.timeout = number(o.get("--timeout", env("HQ_JOB_TIMEOUT", "0")), 0, 604800);
  cfg.log_limit = number(o.get("--log-bytes", env("HQ_LOG_BYTES", "0")), 0);
  cfg.cmd = o.cmd;
  cfg.merge = o.flag("--auto-merge");
  cfg.github = o.flag("--github");
  cfg.interactive = o.flag("--interactive");
  cfg.mailbox = o.get("--mailbox");
  cfg.grace = number(o.get("--detach-grace", env("HQ_DETACH_GRACE", "120")), 0, 604800);
  // Known interactive agents wait for more input instead of exiting.
  cfg.finish = o.get("--finish", "auto");
  const Args known{"claude", "codex", "opencode"};
  auto agent = [&](const string &s) { return std::find(known.begin(), known.end(), s) != known.end(); };
  require(cfg.finish == "auto" || cfg.finish == "off" || agent(cfg.finish),
          "--finish needs auto, off, claude, codex or opencode");
  if (cfg.finish == "auto" && !cfg.cmd.empty())
    cfg.finish = fs::path(cfg.cmd.front()).filename();
  if (!cfg.interactive || !agent(cfg.finish))
    cfg.finish.clear();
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
  // Share negative polls across permanent slots. Never cache a successful
  // claim or a probe that could not reserve a GPU.
  std::mutex probes;
  Clock::time_point next_probe{};
  std::vector<std::jthread> pool;
  for (int i = 0; i < slots; ++i)
    pool.emplace_back([&] {
      int idle = 0;
      while (!quitting) {
        try {
          std::unique_lock probe(probes, std::defer_lock);
          if (!once && !drain) {
            probe.lock();
            if (Clock::now() < next_probe) {
              probe.unlock();
              std::this_thread::sleep_for(100ms);
              continue;
            }
          }
          Reservation slot, accelerator;
          auto offer = cfg.claim;
          bool available = resources_available(memory, disk, load) && slot.acquire("slot", limit);
          if (available && gpu && !accelerator.acquire("gpu", gpu))
            offer["gpu_busy"] = "1";
          auto jobs = available ? c.ask("claim", offer) : Rows{};
          if (probe.owns_lock()) {
            if (available && jobs.empty() && !offer.contains("gpu_busy"))
              next_probe = Clock::now() + std::chrono::milliseconds(std::min(10000, std::max(1000, idle * 200)));
            probe.unlock();
          }
          if (!jobs.empty()) {
            idle = 0;
            auto tags = "," + jobs.front()["tags"] + ",";
            if (accelerator.fd >= 0 && tags.find(",gpu,") == string::npos &&
                tags.find(",cuda,") == string::npos) {
              close(accelerator.fd);
              accelerator.fd = -1;
            }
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
        // Poll quickly after work, then back off to one probe per ten seconds.
        idle = std::min(100, idle ? idle * 2 : 10);
        for (int j = 0; j < idle && !quitting; ++j)
          std::this_thread::sleep_for(100ms);
      }
    });
  pool.clear();
  require(!errors, "worker request failed");
}
} // namespace hq
