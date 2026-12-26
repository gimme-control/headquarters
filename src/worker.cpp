#include "orc.hpp"
#include <condition_variable>
#include <csignal>
#include <future>
#include <unistd.h>
#include <fcntl.h>
#include <sys/file.h>
#include <sys/stat.h>
#include <poll.h>
#include <cerrno>

namespace orc {
namespace {
using Clock = std::chrono::steady_clock;
std::atomic_bool quitting = false;
std::mutex integration;
// All polling processes sharing ORC_HOME compete for these local reservations.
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

// End what a job started in a process group of its own, as agents do for their commands.
// Everything a job starts inherits its mailbox key, which no other process has.
void end_leftovers(const string &key) {
  const string mark = '\0' + ("ORC_MAIL=" + key) + '\0';
  bool found = !key.empty();
  for (int round = 0; found && round < 20; ++round) { // again, because one may have just started another
    found = false;
    std::error_code ec;
    for (auto entry = fs::directory_iterator("/proc", ec); !ec && entry != fs::directory_iterator(); entry.increment(ec)) {
      const auto pid = entry->path().filename().string();
      if (pid.find_first_not_of("0123456789") != string::npos || pid == to_string(getpid()))
        continue;
      std::ifstream file(entry->path() / "environ", std::ios::binary); // empty for a zombie or another user's
      if (('\0' + string(std::istreambuf_iterator<char>(file), {})).find(mark) != string::npos)
        found |= !kill(std::stoi(pid), SIGKILL);
    }
    if (found)
      std::this_thread::sleep_for(20ms);
  }
}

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
  bool interactive, merge, push;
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
        file << "\n[Orc: output truncated at configured byte limit]\n";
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
  const bool chat;
  Client lease;
  fs::path dir, tree, log;
  std::atomic_bool cancelled = false;
  std::atomic_bool blocked = false;
  std::mutex control;
  std::unique_ptr<Process> child;
  // Offline: the coordinator cannot be reached and the agent works on alone.
  std::atomic_bool timed_out = false, replaced = false, offline = false;
  // Bytes from offset that were sent without seeing an answer.
  size_t offset = 0, unanswered = 0;
  string memo;
  Outcome state = Outcome::Failed;
  string detail;
  std::unique_ptr<Turns> turns;
  Attempt(const Config &c, Row row)
      : cfg(c), job(std::move(row)), chat(job["policy"] == "chat"), lease(c.client),
        dir(home / "runs" / job.at("session")), tree(dir / "work"), log(dir / "output") {
    lease.token = job.at("token");
    lease.worker = c.claim.at("worker");
  }
  void note(const string &text) const {
    std::cerr << "worker: job " + job.at("id") + ": " + text + "\n" << std::flush;
  }
  void lost_contact(const std::exception &e) {
    if (!offline.exchange(true))
      note(string("coordinator unreachable, the job continues: ") + e.what());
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
    // The coordinator may have saved a chunk whose reply was lost. It accepts
    // the same bytes again, but not a different chunk at the same offset.
    while (offset < end && f.read(buf.data(), unanswered ? unanswered : buf.size()).gcount()) {
      size_t n = f.gcount();
      // Keep a partial credential for the next read, even across upload calls.
      for (auto key : {"mail", "token"}) {
        const auto &secret = job.at(key);
        require(!secret.empty(), "missing credential");
        for (size_t pos = 0; (pos = buf.find(secret, pos)) != string::npos &&
             pos + secret.size() <= n; pos += secret.size())
          buf.replace(pos, secret.size(), secret.size(), '*');
        if (!unanswered && (!drain || offset + n < end)) {
          for (auto len = std::min(n, secret.size()-1); len; --len)
            if (!buf.compare(n-len, len, secret, 0, len)) {
              n -= len;
              break;
            }
        }
      }
      if (!n)
        break;
      unanswered = n;
      beat({{"offset", to_string(offset)}, {"chunk", hex(buf.substr(0, n))}});
      unanswered = 0;
      offset += n;
      if (n < size_t(f.gcount())) {
        f.clear();
        f.seekg(offset);
      }
      if (cancelled || quitting || (!drain && (blocked || Clock::now() >= deadline)))
        break;
    }
  }
  // Logs of a running job can wait for the connection.
  void stream(bool drain) {
    if (offline)
      return;
    try {
      upload(drain);
    } catch (const Offline &e) {
      lost_contact(e);
    }
  }
  bool stop() const { return cancelled || quitting; }
  // Only ordered control replies may change pause state. Upload replies
  // can arrive out of order and must never clear a human hold.
  bool refresh() {
    std::lock_guard lock(control);
    string status;
    try {
      status = beat();
    } catch (const Offline &e) {
      lost_contact(e);
      return !blocked; // the last instruction still holds
    }
    if (offline.exchange(false))
      note("coordinator reachable again");
    bool pause = status == "blocked";
    if (pause != blocked && !stop()) {
      if (child)
        child->pause(pause);
      if (cfg.interactive || chat) {
        if (pause)
          require(bool(std::ofstream(dir / "paused")), "cannot pause terminal");
        else
          fs::remove(dir / "paused");
      }
      blocked = pause;
    }
    return status == "running";
  }
  // An agent only starts on a fresh answer: a retry may have replaced this
  // attempt. Saving finished work needs no permission from the coordinator.
  bool ready(bool fresh = false) {
    while (!stop()) {
      bool running = refresh(), wait = fresh && offline;
      if (running && !wait)
        return !stop();
      if (!blocked && !wait)
        return false;
      std::this_thread::sleep_for(500ms);
    }
    return false;
  }
  int command(Args args, bool tty, fs::path output) {
    Capture capture(output, chat ? 0 : cfg.log_limit);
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
    Environment vars{{"ORC_BIN", exe},
                     {"ORC_HOME", home},
                     {"ORC_ID", job["id"]},
                     {"ORC_AGENT", job["agent"]},
                     {"ORC_CHAT", chat ? "1" : "0"},
                     {"ORC_MODEL", job["model"]},
                     {"ORC_BRANCH", job["branch"]},
                     {"ORC_PROJECT", lease.project},
                     {"ORC_MAIL", job["mail"]},
                     {"ORC_CONNECT", cfg.mailbox},
                     {"ORC_PROMPT", chat ? "" : job["prompt"]},
                     {"ORC_RUN", job["run"]}};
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
        if (label.empty()) {
          // On Oracle, oracle-job.sh needs its own helper to outlive this and stop the agent.
          if (run.lease.worker.starts_with("laptop-"))
            end_leftovers(run.job["mail"]);
          return;
        }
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
      vars["ORC_OUTPUT"] = output;
      Process start(tmux(label, {"new-session", "-d", "-s", label, "-x", "120", "-y", "40", exe,
                                 "_pane", dir, ";", "set-option", "-w", "remain-on-exit", "on"}),
                    tree, vars, dir / "tmux");
      require(start.wait() == 0, "tmux startup failed");
      session.label = label;
      // A long-lived chat is watched via tmux. Do not archive every terminal redraw.
      if (!chat)
        require(!exec(tmux(label, {"pipe-pane", "-t", "=" + label + ":0.0", "cat > \"$ORC_OUTPUT\""}))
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
          for (int i = 0; !chat && i < 100 && !stop(); ++i) {
            if (checked(tmux(label, {"display-message", "-p", "#{pane_pipe}"})) == "0")
              break;
            std::this_thread::sleep_for(10ms);
          }
          return code;
        }
      }
      if (Clock::now() >= next) {
        stream(false);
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
        next = Clock::now() + (chat ? 5s : 1s);
      }
      std::this_thread::sleep_for(delay);
      delay = std::min(delay * 2, 100ms);
    }
    return 130;
  }
  void execute() {
    if (cfg.push && exec({"git", "cat-file", "-e", job["base"] + "^{commit}"}).code)
      git(".", {"fetch", "-q", "--no-write-fetch-head", "origin", job.at("base")});
    require(!exec({"git", "cat-file", "-e", job["base"] + "^{commit}"}).code,
            "missing base " + job["base"] + ", fetch on worker before retry");
    git(".", {"worktree", "add", "-q", "-b", job["branch"], tree, job["base"]});
    auto g = [&](Args a) { return git(tree, a); };
    auto clean = [&](fs::path path) {
      return git(path, {"status", "--porcelain", "--untracked-files=all"}).empty();
    };
    require(clean(tree), "new worktree dirty");
    if (!ready(true))
      return;
    auto args = cfg.cmd;
    // The known agents all take --model. Other programs read ORC_MODEL.
    const string program = fs::path(args.front()).filename();
    if (!job["model"].empty() && (program == "claude" || program == "codex" || program == "opencode")) {
      auto at = std::find_if(args.begin(), args.end(), [](const string &a) {
        return a == "--" || a == "{prompt}" || a == "--prompt={prompt}";
      });
      args.insert(at, {"--model", job["model"]});
    }
    for (auto &a : args)
      if (a == "{prompt}")
        a = chat ? "" : job["prompt"];
      else if (a == "--prompt={prompt}")
        a = "--prompt=" + (chat ? "" : job["prompt"]);
    if (!chat && !cfg.finish.empty())
      turns = std::make_unique<Turns>(cfg.finish, dir, job["prompt"]);
    int rc = command(args, cfg.interactive || chat, log);
    if (chat && rc == 130)
      rc = 0; // Ctrl-C is a usual way to leave a chat
    stream(true);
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
    commit_work(tree, job["branch"], "Orc assignment " + job["id"]);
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
    if (cfg.push) {
      if (!ready())
        return;
      detail = push_work(tree, job["branch"], candidate) ? "pushed " + job["branch"] + " for review"
                                                         : "push failed, changes retained for review";
    }
    if (question)
      detail = "ended with a question, " + detail;
    if (chat || question || !cfg.merge || !ready())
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
      commit_work(tree, job["branch"], "Orc assignment " + job["id"] + " " + why + ", INCOMPLETE work", true);
      if (git(tree, {"rev-parse", "HEAD"}) != job["base"]) {
        detail += ", INCOMPLETE work committed to " + job["branch"];
        if (cfg.push && !push_work(tree, job["branch"], "HEAD"))
          detail += ", push failed";
      }
    } catch (const std::exception &e) {
      detail += string(", work NOT committed and left in the worktree: ") + e.what();
    }
  }
  // The agent's last message becomes the memo, word for word, unless it wrote one.
  void report() {
    if (memo.find_first_not_of(" \t\r\n") == string::npos)
      return;
    auto body = memo;
    if (body.size() > 60000) {
      size_t end = 60000;
      while (end && (body[end] & 0xC0) == 0x80)
        --end;
      body = body.substr(0, end) + "\n[Orc: message truncated]";
    }
    try {
      std::ofstream(dir / "memo", std::ios::binary) << memo;
      Client mail{cfg.mailbox, lease.project, job["mail"], {}};
      if (mail.ask("show").at(0).at("memo").empty())
        mail.ask("memo", {{"body", body}});
    } catch (const Offline &) {
      throw;
    } catch (const std::exception &e) {
      detail += string(", memo not sent (") + e.what() + "), see the memo file";
    }
  }
  void run() {
    fs::create_directories(dir);
    const int timeout = chat ? 0 : cfg.timeout;
    const auto deadline = Clock::now() + std::chrono::seconds(timeout);
    std::jthread monitor([&](std::stop_token token) {
      std::mutex mutex;
      std::unique_lock lock(mutex);
      std::condition_variable_any wake;
      while (!token.stop_requested()) {
        auto next = Clock::now() + (lease.host.empty() ? 1s : 4s);
        wake.wait_until(lock, token, timeout ? std::min(deadline, next) : next, [] { return false; });
        if (token.stop_requested())
          return;
        if (quitting) {
          cancelled = true;
          return;
        }
        if (timeout && Clock::now() >= deadline) {
          timed_out = true;
          cancelled = true;
          return;
        }
        try {
          refresh();
        } catch (const std::exception &e) {
          note(e.what());
          replaced = true;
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
      detail = detail.empty() ? e.what() : detail + ": " + e.what();
    }
    monitor.request_stop();
    monitor.join();
    if (timed_out || replaced) {
      state = Outcome::Failed;
      detail = timed_out ? "job timeout after " + to_string(cfg.timeout) + " seconds"
                         : "the coordinator ended this attempt";
    } else if (stop()) {
      state = Outcome::Stopped;
      detail = "worker interrupted or stop requested";
    }
    if (state == Outcome::Failed || state == Outcome::Stopped)
      preserve(status_name(state));
    detail += " on " + lease.worker + " in " + dir.string();
    if (turns && !turns->reopen().empty())
      detail += ", reopen in work/ with: " + turns->reopen();
    if (turns && turns->done && !replaced)
      memo = turns->message;
    if (std::ifstream left(dir / "memo", std::ios::binary); left && !turns && !replaced)
      memo.assign(std::istreambuf_iterator<char>(left), {}); // from laptop-job.sh
    if (!lease.host.empty() && !replaced)
      keep();
    deliver(status_name(state), true);
  }
  // The result as a file, so that it survives an outage and a worker restart.
  fs::path kept() const { return dir / "result"; }
  void keep() const {
    Row row{{"state", status_name(state)}, {"detail", detail}, {"memo", memo},
            {"offset", to_string(offset)}, {"unanswered", to_string(unanswered)},
            {"project", lease.project}, {"worker", lease.worker}};
    for (auto key : {"id", "run", "session", "mail", "token"})
      row[key] = job.at(key);
    auto tmp = dir / "result.tmp";
    std::ofstream file(tmp, std::ios::binary);
    file << json(row);
    file.close();
    require(bool(file), "cannot save the result");
    fs::rename(tmp, kept());
  }
  // Safe to repeat from any point. While offline, wait for the connection.
  void deliver(const string &outcome, bool patient) {
    bool reported = false;
    auto pause = 500ms;
    for (;;) {
      try {
        if (!reported) {
          if (!replaced)
            beat(); // renews a lost lease, which the memo needs
          report();
          upload();
          reported = true;
        }
        lease.ask("finish", {{"status", outcome}, {"detail", detail}});
        fs::remove(kept());
        return;
      } catch (const Offline &e) {
        if (!patient || quitting) {
          note(string("result kept, the next worker start delivers it: ") + e.what());
          return;
        }
        lost_contact(e);
      } catch (const Superseded &) {
        fs::remove(kept());
        throw;
      }
      for (auto waited = 0ms; waited < pause && !quitting; waited += 100ms)
        std::this_thread::sleep_for(100ms);
      pause = std::min(pause * 2, 5000ms);
    }
  }
};
// Results an earlier worker with this name could not deliver.
std::vector<Row> kept_results(const Config &cfg) {
  std::vector<Row> found;
  if (cfg.client.host.empty() || !fs::is_directory(home / "runs"))
    return found;
  for (auto &run : fs::directory_iterator(home / "runs")) {
    std::ifstream file(run.path() / "result", std::ios::binary);
    if (!file)
      continue;
    try {
      auto row = parse(string(std::istreambuf_iterator<char>(file), {}));
      if (row.at("project") == cfg.client.project && row.at("worker") == cfg.claim.at("worker") &&
          run.path().filename() == row.at("session")) {
        // Validate before constructing an Attempt on the delivery thread.
        for (auto key : {"id", "run", "mail", "token"})
          require(row.contains(key) && !row.at(key).empty(), "invalid saved result");
        found.push_back(std::move(row));
      }
    } catch (const std::exception &e) {
      std::cerr << "worker: unreadable result in " << run.path() << ": " << e.what() << '\n';
    }
  }
  return found;
}
void deliver_kept(const Config &cfg, const std::vector<Row> &results, bool patient) {
  for (const auto &row : results) {
    if (quitting)
      return;
    Attempt old(cfg, row);
    try {
      old.detail = row.at("detail");
      old.memo = row.at("memo");
      old.offset = std::stoull(row.at("offset"));
      // This is passed directly to read() on a fixed-size upload buffer.
      old.unanswered = size_t(number(row.at("unanswered"), 0, int(log_batch)));
      old.deliver(row.at("state"), patient);
    } catch (const Superseded &) {
      old.note("result not needed any more, the work stays on its branch");
    } catch (const std::exception &e) {
      old.note(string("cannot deliver the kept result: ") + e.what());
    }
  }
}
} // namespace
void commit_work(const fs::path &tree, const string &branch, const string &message, bool rescue) {
  // Repository hooks and signing prompts must not block a rescue commit.
  auto run = [&](Args args) {
    if (rescue)
      args.insert(args.begin(), {"-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false"});
    return git(tree, args);
  };
  require(run({"rev-parse", "--symbolic-full-name", "HEAD"}) == "refs/heads/" + branch, "the agent switched branches");
  if (run({"status", "--porcelain", "--untracked-files=all"}).empty())
    return;
  if (rescue) // a killed Git process leaves its lock behind
    fs::remove(tree / run({"rev-parse", "--git-path", "index.lock"}));
  run({"add", "-A", "--", "."});
  run({"commit", "-q", "-m", message});
}
bool push_work(const fs::path &tree, const string &branch, const string &commit) {
  // Only ever this job's own branch, and never forced.
  require(branch.starts_with("orc/orc-"), "invalid branch");
  return !exec({"git", "-C", tree, "push", "-q", "origin", commit + ":refs/heads/" + branch}).code;
}
int pane(Args input) {
  require(input.size() == 2 && !env("ORC_MAIL").empty(), "invalid pane");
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
    // Orc saw the agent finish. Allow it a moment to exit by itself.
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
void worker(Client c, Options o) {
  bool once = o.flag("--once");
  // Keep going until nothing is queued, then exit.
  bool drain = o.flag("--drain");
  int slots = number(o.get("--concurrency", "1"), 1, 128);
  const int limit = number(o.get("--machine-slots", env("ORC_MACHINE_SLOTS", "0")), 0, 128);
  const int gpu = number(o.get("--gpu-slots", env("ORC_GPU_SLOTS", "0")), 0, 128);
  const int memory = number(env("ORC_MIN_FREE_MIB", "0"), 0);
  const int disk = number(env("ORC_MIN_DISK_MIB", "0"), 0);
  const int load = number(env("ORC_MAX_LOAD", "0"), 0);
  Config cfg{};
  cfg.client = c;
  cfg.timeout = number(o.get("--timeout", env("ORC_JOB_TIMEOUT", "0")), 0, 604800);
  cfg.log_limit = number(o.get("--log-bytes", env("ORC_LOG_BYTES", "0")), 0);
  cfg.cmd = o.cmd;
  cfg.merge = o.flag("--auto-merge");
  cfg.push = o.flag("--push");
  cfg.interactive = o.flag("--interactive");
  cfg.mailbox = o.get("--mailbox", c.host);
  cfg.grace = number(o.get("--detach-grace", env("ORC_DETACH_GRACE", "120")), 0, 604800);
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
  require(!cfg.push || (!cfg.merge && c.host.empty()), "--push needs a local worker without --auto-merge");
  if (!c.host.empty()) {
    require(!cfg.merge, "remote integration requires local review");
    name(cfg.mailbox);
  }
  cfg.claim = {{"worker", name(o.get("--name", "local"))},
               {"agent", o.get("--agent", "default")},
               {"tags", o.get("--tags")},
               {"slots", to_string(slots)},
               {"interactive", cfg.interactive ? "1" : "0"},
               {"chats", o.flag("--chats") ? "1" : "0"},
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
          "ORC_HOME inside repository");
  if (cfg.merge)
    cfg.target = git(".", {"symbolic-ref", "HEAD"});
  std::signal(SIGINT, [](int) { quitting = true; });
  std::signal(SIGTERM, [](int) { quitting = true; });
  std::atomic_bool errors = false;
  // Share negative polls across permanent slots. Never cache a successful
  // claim or a probe that could not reserve a GPU.
  std::mutex probes, opening;
  Clock::time_point next_probe{};
  const bool chats = cfg.claim["chats"] == "1";
  std::atomic_int busy = 0;
  std::vector<std::future<void>> sessions;
  auto attempt = [&](const Row &job) {
    try {
      Attempt(cfg, job).run();
    } catch (const std::exception &e) {
      std::cerr << "worker: " << e.what() << '\n';
      errors = true;
    }
  };
  // Look before new jobs start, so that only leftovers are found.
  std::vector<std::jthread> pool;
  if (auto results = kept_results(cfg); !results.empty())
    pool.emplace_back([&cfg, results, patient = !once && !drain] { deliver_kept(cfg, results, patient); });
  // One more than there are slots, to open chats while every slot is busy.
  for (int i = 0; i < slots + (chats && !once && !drain); ++i)
    pool.emplace_back([&, spare = i == slots] {
      int idle = 0;
      while (!quitting) {
        if (spare && busy < slots) {
          std::this_thread::sleep_for(100ms);
          continue;
        }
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
          bool available = resources_available(memory, disk, load);
          if (available && !slot.acquire("slot", limit)) {
            available = chats;
            offer["jobs"] = "0";
          }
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
            if (jobs.front()["policy"] == "chat") {
              std::lock_guard lock(opening);
              std::erase_if(sessions, [](auto &chat) { return chat.wait_for(0s) == std::future_status::ready; });
              sessions.push_back(std::async(std::launch::async, attempt, jobs.front()));
            } else {
              ++busy;
              attempt(jobs.front());
              --busy;
            }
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
  sessions.clear(); // waits for the chats
  require(!errors, "worker request failed");
}
} // namespace orc
