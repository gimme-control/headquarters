// Reopen and watch Oracle jobs.
//
// Laptop side: `hq attach ID` and `hq watch ID` run this program on Oracle over
// the user's own SSH login (hq.oracleLogin), never over HQ's restricted keys:
//
//   ssh -t ALIAS .local/bin/hq-cli _oracle open PROJECT ID LABEL [--stop]
//   ssh -T ALIAS .local/bin/hq-cli _oracle watch PROJECT ID LABEL
//
// Server side: the HQ account looks the job up in its own database, holds the
// run's attach lock while the session is open, starts the agent as hq-agent
// with the same systemd restrictions as scripts/oracle-job.sh, and afterwards
// patches the changes onto the job branch exactly like a finished job.
#include "hq.hpp"
#include <cerrno>
#include <csignal>
#include <ctime>
#include <fcntl.h>
#include <iomanip>
#include <pwd.h>
#include <signal.h>
#include <sstream>
#include <sys/file.h>
#include <unistd.h>

namespace hq {
namespace {
using Clock = std::chrono::steady_clock;
volatile std::sig_atomic_t hangup = 0, interrupted = 0;

string get(const Row &r, const string &key) {
  auto it = r.find(key);
  return it == r.end() ? string{} : it->second;
}
string trim(string s) {
  while (!s.empty() && (s.back() == '\n' || s.back() == '\r' || s.back() == ' '))
    s.pop_back();
  return s;
}
bool label_ok(const string &s) {
  // hq-TASK-RUN-<20 hex>, as created by claim() in store.cpp.
  if (!s.starts_with("hq-"))
    return false;
  size_t i = 3;
  for (int part = 0; part < 2; ++part) {
    const size_t start = i;
    while (i < s.size() && s[i] >= '0' && s[i] <= '9')
      ++i;
    if (i == start || i - start > 18 || i >= s.size() || s[i] != '-')
      return false;
    ++i;
  }
  return s.size() - i == 20 && s.find_first_not_of("0123456789abcdef", i) == string::npos;
}
string label(const string &s) {
  require(label_ok(s), "invalid run label: " + s);
  return s;
}
bool object_id(const string &s) {
  return (s.size() == 40 || s.size() == 64) && s.find_first_not_of("0123456789abcdef") == string::npos;
}
bool session_id(const string &s) {
  return s.size() >= 32 && s.size() <= 64 &&
         s.find_first_not_of("0123456789abcdefABCDEF-") == string::npos;
}
string mebibytes(const string &bytes) {
  if (bytes.empty() || bytes.find_first_not_of("0123456789") != string::npos || bytes.size() > 18)
    return "unknown size";
  std::ostringstream s;
  s << std::fixed << std::setprecision(1) << double(std::stoull(bytes)) / 1048576.0 << " MiB";
  return s.str();
}
string when(const string &epoch) {
  if (epoch.empty() || epoch.find_first_not_of("0123456789") != string::npos || epoch.size() > 18)
    return "an unknown time";
  std::time_t t = std::time_t(std::stoll(epoch));
  std::tm tm{};
  gmtime_r(&t, &tm);
  std::ostringstream s;
  s << std::put_time(&tm, "%Y-%m-%d %H:%M UTC");
  return s.str();
}

// ---------------------------------------------------------------- laptop side

string configured(const char *variable, const string &key) {
  auto value = env(variable);
  if (!value.empty())
    return value;
  auto r = exec({"git", "config", "--local", "--get", key});
  return r.code == 0 ? trim(r.out) : string{};
}

string login_alias(const Client &c) {
  auto alias = configured("HQ_ORACLE_LOGIN", "hq.oracleLogin");
  if (alias.empty())
    fail("attach and watch for Oracle jobs use your own SSH login to the server, not HQ's\n"
         "restricted keys. Add a host entry to ~/.ssh/config, for example\n\n"
         "  Host oracle-login\n"
         "      HostName ORACLE_IP\n"
         "      User ubuntu\n\n"
         "check that `ssh oracle-login true` works, then run in this repository\n\n"
         "  git config --local hq.oracleLogin oracle-login\n\n"
         "or export HQ_ORACLE_LOGIN=oracle-login");
  bool valid = alias.size() <= 128 && alias.front() != '-' &&
               alias.find_first_not_of("0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_-.@") ==
                   string::npos;
  require(valid, "invalid hq.oracleLogin SSH alias: use a plain host alias from ~/.ssh/config");
  require(alias != c.host,
          "hq.oracleLogin is HQ's coordinator alias " + alias +
              ", whose key only runs `serve`. Configure your ordinary SSH login instead");
  return alias;
}

string remote_program() {
  auto bin = configured("HQ_ORACLE_BIN", "hq.oracleBin");
  if (bin.empty())
    bin = ".local/bin/hq-cli"; // relative to the login's home directory
  require(bin.front() != '-' &&
              bin.find_first_not_of("0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_-./") ==
                  string::npos,
          "invalid hq.oracleBin");
  return bin;
}

// Every remote word is validated to [A-Za-z0-9_.@/-], so the remote shell
// that OpenSSH hands the command to cannot interpret any of it.
Args ssh(const string &alias, bool tty, const Args &words) {
  Args cmd{"ssh", tty ? "-t" : "-Tn", "-oServerAliveInterval=15", "-oServerAliveCountMax=4", "--", alias};
  cmd.insert(cmd.end(), words.begin(), words.end());
  return cmd;
}

string agent_title(const string &agent) { return agent == "codex" ? "Codex" : "Claude"; }

int oracle_attach(const Client &c, const Row &r, bool yes) {
  const auto id = get(r, "id"), agent = get(r, "agent"), session = get(r, "session");
  require(!session.empty(), "assignment #" + id + " has no run on Oracle to reopen" +
                                (get(r, "status") == "queued" ? " (it is queued)" : ""));
  label(session);
  require(agent == "claude" || agent == "codex",
          "Oracle can only reopen claude or codex sessions, not " + agent);
  const bool running = get(r, "run_status") == "running";
  const auto alias = login_alias(c);
  const auto bin = remote_program();
  require(isatty(STDIN_FILENO) && isatty(STDOUT_FILENO), "attach needs an interactive terminal");
  if (running) {
    std::cout << "Assignment #" << id << " is running unattended on Oracle (" << agent << ", run "
              << session << ").\n"
              << "Attaching will:\n"
              << "  1. stop the unattended run, as `hq stop " << id << "` would,\n"
              << "  2. reopen the same " << agent_title(agent)
              << " conversation in its working copy, as hq-agent, over your SSH login " << alias
              << ",\n"
              << "  3. save any changes to branch " << get(r, "branch") << " when you leave.\n"
              << "The unattended run does not continue by itself afterwards.\n";
    if (!yes) {
      std::cout << "Stop it and open the session? [y/N] " << std::flush;
      string answer;
      std::getline(std::cin, answer);
      answer = trim(answer);
      if (answer != "y" && answer != "Y" && answer != "yes") {
        std::cout << "Nothing changed.\n";
        return 1;
      }
    }
  }
  Args words{bin, "_oracle", "open", name(c.project), to_string(number(id)), session};
  if (running)
    words.push_back("--stop");
  std::cout << std::flush;
  int rc = terminal(ssh(alias, true, words));
  if (rc == 255)
    std::cerr << "hq: the SSH connection to " << alias << " failed or dropped. If the session had "
              << "opened, Oracle stops it and saves its changes to " << get(r, "branch")
              << " by itself. See `hq thread " << id << "`, or run `hq attach " << id
              << "` again.\n";
  else if (rc == 127)
    std::cerr << "hq: Oracle has no " << bin << ". Install hq-cli there or set hq.oracleBin.\n";
  else if (rc != 0)
    std::cerr << "hq: Oracle reported a problem (exit " << rc << "). If it did not recognise "
              << "`_oracle`, upgrade hq-cli on Oracle.\n";
  return rc;
}

int watch(const Client &c, const Row &r) {
  const auto id = get(r, "id"), session = get(r, "session");
  if (get(r, "worker") == "oracle") {
    require(!session.empty(), "assignment #" + id + " has not started on Oracle yet");
    label(session);
    auto alias = login_alias(c);
    return terminal(ssh(alias, false, {remote_program(), "_oracle", "watch", name(c.project),
                                       to_string(number(id)), session}));
  }
  require(get(r, "run_status") == "running", "no live run to watch");
  require(get(r, "interactive") == "1",
          "watch shows interactive runs and Oracle jobs. For this headless run use hq logs " + id);
  // Read-only tmux client: keys are ignored, the run is not disturbed.
  auto lab = name(session);
  Args cmd{"tmux", "-L", lab, "attach-session", "-r", "-t", "=" + lab};
  if (!get(r, "host").empty() && env("HQ_ATTACH") != "local") {
    require(env("HQ_ATTACH") == get(r, "worker") + "=" + get(r, "host"),
            "remote watch requires trusted HQ_ATTACH=WORKER=ALIAS");
    cmd.insert(cmd.begin(), {"ssh", "-tt", name(get(r, "host"))});
  }
  return terminal(cmd);
}

// ---------------------------------------------------------------- server side

void on_signal(int signal) {
  if (signal == SIGHUP || signal == SIGTERM)
    hangup = 1;
  interrupted = 1;
}

fs::path oracle_home(const string &project) {
  fs::path user = env("HOME");
  require(user.is_absolute(), "HOME is not set");
  auto own = user / ".local/state/hq-projects" / project / "state";
  if (fs::is_regular_file(own / "launch" / project))
    return own;
  auto shared = user / ".local/state/hq-cli";
  require(fs::is_regular_file(shared / "launch" / project),
          "this login has no Oracle launcher for project " + project +
              ". Point hq.oracleLogin at the account that runs HQ on Oracle");
  return shared;
}

Row read_meta(const fs::path &file) {
  Row meta;
  std::ifstream in(file);
  string line;
  while (std::getline(in, line)) {
    auto eq = line.find('=');
    if (eq != string::npos && eq > 0)
      meta[line.substr(0, eq)] = line.substr(eq + 1);
  }
  return meta;
}

void write_meta(const fs::path &file, const Row &meta) {
  auto tmp = file.string() + ".tmp";
  std::ofstream out(tmp, std::ios::trunc);
  out << "version=" << get(meta, "version") << '\n';
  for (auto &[key, value] : meta)
    if (key != "version") {
      require(value.find('\n') == string::npos, "invalid resume record");
      out << key << '=' << value << '\n';
    }
  out.close();
  require(bool(out), "cannot update resume record");
  fs::rename(tmp, file);
}

struct Server {
  string project, id, lab;
  Client local;
  fs::path run, agent_home, copy;
  std::ofstream journal;

  Server(const string &p, const string &task, const string &l)
      : project(p), id(task), lab(l), local{"", p, "", ""} {
    run = home / "runs" / lab;
    agent_home = env("ORACLE_AGENT_HOME", "/var/lib/hq-agent");
    // systemd splits these properties on whitespace, and they must be exact.
    require(agent_home.is_absolute() && agent_home == agent_home.lexically_normal() &&
                agent_home.string().find_first_of(" \t\n\"'\\;") == string::npos,
            "invalid ORACLE_AGENT_HOME");
    copy = agent_home / "jobs" / lab;
  }

  Row show() { return local.ask("show", {{"id", id}}).at(0); }
  Row verified() {
    auto task = show();
    require(get(task, "session") == lab,
            "assignment #" + id + " now has a different run, or this SSH login reaches another HQ. "
            "Check hq show " + id);
    require(get(task, "worker") == "oracle", "assignment #" + id + " did not run on Oracle");
    return task;
  }
  void say(const string &text) {
    if (journal.is_open()) {
      journal << when(to_string(std::time(nullptr))) << "  " << text << std::endl;
    }
    if (!hangup)
      std::cout << text << std::endl;
  }

  Args isolated(const string &unit, const fs::path &cwd, const fs::path &writable, bool pty) const {
    Args a{"sudo", "-n", "systemd-run", "--quiet", "--collect", "--unit=" + unit};
    if (pty)
      a.push_back("--pty");
    else {
      a.push_back("--wait");
      a.push_back("--pipe");
    }
    a.insert(a.end(), {"--uid=hq-agent", "--gid=hq-agent", "--working-directory=" + cwd.string()});
    // Keep in step with as_agent in scripts/oracle-job.sh.
    for (auto &property :
         Args{"NoNewPrivileges=yes", "ProtectSystem=strict", "ProtectHome=yes",
              "InaccessiblePaths=/var/tmp", "TemporaryFileSystem=" + (agent_home / "jobs").string() + ":ro",
              "BindPaths=" + copy.string(), "TemporaryFileSystem=/tmp:rw,nosuid,nodev,size=512M,mode=1777",
              "ReadWritePaths=" + writable.string(), "UMask=0077", "CPUQuota=100%", "TasksMax=256",
              "LimitFSIZE=512M", "PrivateDevices=yes", "ProtectKernelTunables=yes",
              "ProtectControlGroups=yes", "RestrictSUIDSGID=yes", "IPAddressDeny=169.254.169.254",
              "MemoryMax=2G"}) {
      a.push_back("-p");
      a.push_back(property);
    }
    return a;
  }

  bool loaded(const string &pattern) {
    auto r = exec({"systemctl", "list-units", "--plain", "--no-legend", "--no-pager", pattern});
    require(r.code == 0, "cannot query systemd: " + r.error);
    return r.out.find_first_not_of(" \t\r\n") != string::npos;
  }
  bool settle(const string &pattern, int seconds) {
    for (int i = 0; i < seconds * 2; ++i) {
      if (!loaded(pattern))
        return true;
      std::this_thread::sleep_for(500ms);
    }
    return !loaded(pattern);
  }
  bool stop_session() {
    const auto unit = "hq-open-" + lab + ".service";
    if (!loaded(unit))
      return true;
    exec({"sudo", "-n", "systemctl", "stop", unit});
    if (settle(unit, 30))
      return true;
    exec({"sudo", "-n", "systemctl", "kill", "--signal=SIGKILL", unit});
    return settle(unit, 10);
  }

  int open(bool stop) {
    const auto lockfile = run / "attached";
    int fd = ::open(lockfile.c_str(), O_CREAT | O_RDWR | O_NOFOLLOW | O_CLOEXEC, 0600);
    require(fd >= 0, "cannot create attach lock");
    struct Lock {
      int fd;
      ~Lock() { close(fd); }
    } lock{fd};
    if (flock(fd, LOCK_EX | LOCK_NB)) {
      require(errno == EWOULDBLOCK, "cannot take attach lock");
      fail("run " + lab + " is already open in another session, or HQ is removing its expired copy");
    }
    journal.open(run / "attach.log", std::ios::app);

    auto task = verified();
    if (get(task, "run_status") == "running") {
      require(stop, "assignment #" + id + " is running. Run hq attach " + id + " again to confirm stopping it");
      // Never stop a run that could not be reopened afterwards.
      try {
        plan(task);
      } catch (const std::exception &e) {
        fail(string(e.what()) + ". The run was not stopped");
      }
      say("Stopping the unattended run of assignment #" + id + "...");
      local.ask("stop", {{"id", id}});
      auto deadline = Clock::now() + 120s;
      while (get(task = verified(), "run_status") == "running") {
        require(!interrupted, "interrupted while the run was stopping. Nothing was opened; run hq attach " + id +
                                  " again");
        require(Clock::now() < deadline, "the run did not stop within two minutes. Nothing was opened; "
                                         "check hq show " + id);
        std::this_thread::sleep_for(500ms);
      }
      say("Stopped (" + get(task, "status") + ").");
    }
    // The job's own systemd units must be gone, so only one agent ever uses
    // this conversation and working copy.
    require(settle("hq-job-" + lab + "-*", 60),
            "the job's agent process is still shutting down. Nothing was opened; try again shortly");
    // We hold the lock, so a loaded session unit is left over from a helper
    // that died. Stop it; its changes are captured below with this session's.
    require(stop_session(), "a previous session for this run is still running and could not be stopped");
    task = verified();
    require(get(task, "run_status") != "running" && get(task, "status") != "queued",
            "assignment #" + id + " was queued or started again meanwhile. Nothing was opened");
    auto [meta, agent, session] = plan(task);
    return launch(task, meta, agent, session);
  }

  struct Plan {
    Row meta;
    string agent, session;
  };
  // Everything needed to reopen this run, checked against HQ's own records.
  Plan plan(const Row &task) {
    const string codex = "this Codex run recorded no session ID, so it cannot be reopened. Codex resume is "
                         "off by default: after confirming that `codex exec --json` and `codex resume ID` "
                         "work on Oracle, set Environment=ORACLE_CODEX_RESUME=1 in the worker unit. The "
                         "job's changes are on branch " + get(task, "branch");
    auto meta = read_meta(run / "resume.env");
    if (meta.empty()) {
      auto removed = read_meta(run / "resume.removed");
      if (get(removed, "agent") == "codex" && get(removed, "session").empty())
        fail(codex);
      if (!removed.empty())
        fail("this run's kept copy was removed (kept for " + get(removed, "hours") +
             " hours, or no session was recorded). Its captured changes are on branch " +
             get(task, "branch"));
      fail("this run kept no session to reopen: it ran before resume support. Any changes it "
           "made are on branch " + get(task, "branch"));
    }
    require(get(meta, "version") == "1", "unsupported resume record version " + get(meta, "version"));
    const auto agent = get(meta, "agent");
    require(agent == get(task, "agent") && (agent == "claude" || agent == "codex"),
            "resume record does not match the assignment");
    // Prefer the ID the agent itself reported over the one HQ chose for it.
    string session;
    {
      std::ifstream in(run / "agent-session");
      string reported;
      if (in && std::getline(in, reported) && session_id(trim(reported)))
        session = trim(reported);
    }
    if (session.empty())
      session = get(meta, "session");
    if (!session_id(session)) {
      if (agent == "codex")
        fail(codex);
      fail("no session ID was recorded for this run, so it cannot be reopened");
    }
    require(get(meta, "copy") == copy.string(), "resume record names an unexpected working copy");
    require(object_id(get(meta, "base")), "resume record has no valid base commit");
    require(!exec({"sudo", "-n", "-u", "hq-agent", "test", "-d", (copy / "work").string()}).code,
            "the kept working copy is gone. Captured changes are on branch " + get(task, "branch"));
    return {meta, agent, session};
  }

  int launch(const Row &task, Row meta, const string &agent, const string &session) {
    const int hours = std::max(1, number(get(meta, "hours").empty() ? "72" : get(meta, "hours"), 0, 99999));
    meta["expires"] = to_string(std::time(nullptr) + hours * 3600L);
    write_meta(run / "resume.env", meta);

    say("Opening " + agent_title(agent) + " session " + session + " for assignment #" + id + " in " +
        (copy / "work").string() + " as hq-agent.\nLeave it as usual (for Claude, /exit or Ctrl+D). "
        "HQ then saves changes to branch " + get(task, "branch") + ".");
    std::cout << std::flush;
    const int limit = number(env("ORACLE_ATTACH_MAX_SECONDS", "43200"), 60, 604800);
    auto cmd = isolated("hq-open-" + lab, copy / "work", agent_home, true);
    auto term = env("TERM", "xterm-256color");
    if (term.size() > 64 ||
        term.find_first_not_of("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-._+") !=
            string::npos)
      term = "xterm-256color";
    cmd.insert(cmd.end(), {"-p", "RuntimeMaxSec=" + to_string(limit), "--setenv=TERM=" + term,
                           "--setenv=LANG=C.UTF-8", "--"});
    if (agent == "claude")
      cmd.insert(cmd.end(), {"claude", "--resume", session, "--strict-mcp-config"});
    else
      cmd.insert(cmd.end(), {"codex", "resume", session});
    int rc = -1;
    try {
      rc = terminal(cmd);
    } catch (const std::exception &e) {
      say(string("Could not start the session: ") + e.what());
    }
    if (hangup)
      say("The SSH connection dropped. Stopping the session and saving its changes.");
    else if (rc != 0)
      say(agent_title(agent) + " ended with exit code " + to_string(rc) + ". Saving changes anyway.");
    if (!stop_session()) {
      say("The session unit is still running, so changes were NOT saved yet. They remain in the kept "
          "copy. Run hq attach " + id + " again later to save them.");
      return 3;
    }
    return save(meta, task);
  }

  // Same path as a finished job: snapshot as hq-agent, diff, apply in HQ's
  // worktree, commit on the job branch and push it (never forced).
  int save(Row meta, const Row &task) {
    const auto previous = get(meta, "captured").empty() ? get(meta, "base") : get(meta, "captured");
    require(object_id(previous), "resume record has no valid snapshot");
    const auto keep = [&](const string &why, const fs::path &patch) {
      say("Changes were NOT saved to the branch: " + why +
          "\nNothing was lost: they remain in the kept copy" +
          (patch.empty() ? string{} : " and in " + patch.string()) + ". Run hq attach " + id +
          " again to retry, or apply the patch by hand.");
      try {
        local.ask("send", {{"id", id}, {"body", "Interactive Oracle session ended, but its changes were not "
                                                "saved: " + why}});
      } catch (...) {
      }
      return 3;
    };
    auto snap = exec([&] {
      auto a = isolated("hq-open-" + lab + "-snap", copy / "work", copy, false);
      a.insert(a.end(), {"--", "bash", "-c",
                         "git add -A && t=$(git write-tree) && { git update-ref refs/hq/captured \"$t\" || true; } "
                         "&& printf '%s\\n' \"$t\""});
      return a;
    }());
    const auto tree = trim(snap.out);
    if (snap.code || !object_id(tree))
      return keep("could not snapshot the working copy (" + trim(snap.error) + ")", {});

    const auto stamp = to_string(std::time(nullptr));
    const auto patch = run / ("attach-" + stamp + ".patch");
    {
      auto a = isolated("hq-open-" + lab + "-patch", copy / "work", copy, false);
      a.insert(a.end(), {"--", "git", "diff", "--binary", "--no-color", "--no-ext-diff", "--no-textconv",
                         "--src-prefix=a/", "--dst-prefix=b/", previous, tree});
      Process diff(a, run, {}, patch, {}, false, false, -1, false, run / "attach-patch.err");
      if (diff.wait())
        return keep("could not compute the patch", {});
    }
    std::error_code ec;
    if (fs::file_size(patch, ec) == 0 && !ec) {
      fs::remove(patch, ec);
      meta["captured"] = tree;
      write_meta(run / "resume.env", meta);
      say("No file changes in this session, nothing to save.");
      report(meta);
      return 0;
    }

    const auto worktree = run / "work";
    const auto branch = get(task, "branch");
    if (branch != "hq/" + lab || !fs::is_directory(worktree))
      return keep("HQ's worktree for this run is missing", patch);
    auto head = exec({"git", "-C", worktree.string(), "symbolic-ref", "HEAD"});
    if (head.code || trim(head.out) != "refs/heads/" + branch)
      return keep("HQ's worktree is no longer on " + branch, patch);
    auto applied = exec({"git", "-C", worktree.string(), "apply", "--index", "--whitespace=nowarn", patch.string()});
    if (applied.code)
      return keep("the patch did not apply (" + trim(applied.error) + ")", patch);
    auto added = exec({"git", "-C", worktree.string(), "add", "-A", "--", "."});
    auto commit = added.code ? added
                             : exec({"git", "-C", worktree.string(), "commit", "-q", "-m",
                                     "HQ interactive session for assignment " + id});
    if (commit.code)
      return keep("the commit failed (" + trim(commit.error.empty() ? commit.out : commit.error) +
                      "). The changes are staged in " + worktree.string(),
                  patch);
    meta["captured"] = tree;
    write_meta(run / "resume.env", meta);
    fs::remove(patch, ec);
    const auto sha = trim(exec({"git", "-C", worktree.string(), "rev-parse", "HEAD"}).out);
    const auto stat = trim(exec({"git", "-C", worktree.string(), "diff", "--shortstat", "HEAD^", "HEAD"}).out);
    string pushed = "kept on Oracle (no origin remote)";
    const auto ref = "refs/heads/" + branch;
    if (ref.starts_with("refs/heads/hq/hq-") &&
        !exec({"git", "-C", worktree.string(), "remote", "get-url", "--push", "origin"}).code)
      pushed = exec({"git", "-C", worktree.string(), "push", "-q", "origin", "HEAD:" + ref}).code
                   ? "push failed, the commit is kept on Oracle"
                   : "pushed to origin";
    const auto summary = "Interactive Oracle session saved" + (stat.empty() ? string{} : ": " + stat) +
                         ". Commit " + sha.substr(0, 12) + " on " + branch + ", " + pushed + ".";
    say(summary);
    try {
      local.ask("send", {{"id", id}, {"body", summary}});
    } catch (const std::exception &e) {
      say(string("(Could not add this to the assignment thread: ") + e.what() + ")");
    }
    report(meta);
    return 0;
  }

  void report(Row meta) {
    auto du = exec({"sudo", "-n", "-u", "hq-agent", "du", "-sb", copy.string()});
    auto bytes = du.code ? string{} : du.out.substr(0, du.out.find_first_of(" \t\n"));
    if (!bytes.empty() && bytes.find_first_not_of("0123456789") == string::npos) {
      meta["bytes"] = bytes;
      try {
        write_meta(run / "resume.env", meta);
      } catch (...) {
      }
    }
    say("The working copy (" + mebibytes(get(meta, "bytes")) + ") is kept until " + when(get(meta, "expires")) +
        ". Reopen with: hq attach " + id);
  }

  // ------------------------------------------------------------------ watch

  int follow() {
    const auto file = run / "session.jsonl";
    const bool recorded = fs::exists(run / "resume.env") || fs::exists(run / "resume.removed");
    auto task = verified();
    std::cout << "Watching assignment #" << id << " (" << get(task, "agent") << ", run " << lab
              << ") read-only. Ctrl-C stops watching, the job keeps running.\n"
              << std::flush;
    bool waiting = false;
    while (!fs::exists(file)) {
      if (!recorded || get(task, "run_status") != "running") {
        std::cout << "No transcript was recorded for this run (it started before watch support). Use hq logs "
                  << id << ".\n";
        return 2;
      }
      if (!waiting)
        std::cout << "Waiting for the agent to start...\n" << std::flush;
      waiting = true;
      std::this_thread::sleep_for(1s);
      task = verified();
    }
    int fd = ::open(file.c_str(), O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
    require(fd >= 0, "cannot read the transcript");
    struct Close {
      int fd;
      ~Close() { close(fd); }
    } guard{fd};
    string pending;
    char buf[65536];
    auto checked = Clock::now();
    bool ending = false;
    for (;;) {
      auto n = ::read(fd, buf, sizeof(buf));
      if (n < 0 && errno == EINTR)
        continue;
      require(n >= 0, "cannot read the transcript");
      if (n > 0) {
        pending.append(buf, size_t(n));
        size_t start = 0;
        for (size_t end; (end = pending.find('\n', start)) != string::npos; start = end + 1)
          render(pending.substr(start, end - start));
        pending.erase(0, start);
        if (pending.size() > 16 * 1048576) {
          std::cout << "[an event over 16 MiB is not shown]\n";
          pending.clear();
        }
        std::cout << std::flush;
        continue;
      }
      if (ending) {
        if (!pending.empty())
          render(pending);
        std::cout << "[run ended: " << get(task, "status") << "]\n" << std::flush;
        return 0;
      }
      if (Clock::now() - checked >= 1s) {
        task = show();
        checked = Clock::now();
        // One more read after the run ends picks up its last lines.
        ending = get(task, "session") != lab || get(task, "run_status") != "running";
        continue;
      }
      std::this_thread::sleep_for(200ms);
    }
  }

  // Agent output may contain terminal escape sequences. Show text only.
  static string clean(const string &s) {
    string out;
    out.reserve(s.size());
    for (size_t i = 0; i < s.size(); ++i) {
      unsigned char c = s[i];
      if (c == 0xC2 && i + 1 < s.size() && (unsigned char)s[i + 1] >= 0x80 && (unsigned char)s[i + 1] <= 0x9F) {
        ++i; // C1 control in UTF-8
        continue;
      }
      if ((c < 32 && c != '\n' && c != '\t') || c == 127)
        continue;
      out += char(c);
    }
    return out;
  }
  static string cut(string s, size_t width) {
    if (s.size() <= width)
      return s;
    size_t n = width;
    while (n > 0 && (static_cast<unsigned char>(s[n]) & 0xC0) == 0x80)
      --n;
    return s.substr(0, n) + "...";
  }
  static string preview(const string &text, size_t lines, size_t width, const string &indent) {
    std::istringstream in(clean(text));
    string line, out;
    size_t shown = 0, total = 0;
    while (std::getline(in, line)) {
      ++total;
      if (shown < lines) {
        out += indent + cut(line, width) + "\n";
        ++shown;
      }
    }
    if (total > shown)
      out += indent + "... (" + to_string(total - shown) + " more lines)\n";
    return out;
  }

  static void render(const string &line) {
    if (line.find_first_not_of(" \t\r") == string::npos)
      return;
    auto &out = std::cout;
    if (sql("SELECT json_valid(:s) AS ok", {{"s", line}}).at(0).at("ok") != "1") {
      out << clean(line) << '\n';
      return;
    }
    auto e = sql(R"SQL(SELECT json_type(:s) AS jt, json_extract(:s,'$.type') AS type,
      json_extract(:s,'$.subtype') AS subtype, json_extract(:s,'$.session_id') AS session,
      json_extract(:s,'$.model') AS model, json_extract(:s,'$.result') AS result,
      json_extract(:s,'$.is_error') AS is_error, json_extract(:s,'$.num_turns') AS turns,
      json_extract(:s,'$.total_cost_usd') AS cost, json_extract(:s,'$.thread_id') AS thread,
      json_type(:s,'$.message.content') AS content_type,
      CASE json_type(:s,'$.message.content') WHEN 'text' THEN json_extract(:s,'$.message.content') END AS content,
      CASE json_type(:s,'$.message') WHEN 'text' THEN json_extract(:s,'$.message') END AS message,
      json_extract(:s,'$.error.message') AS error,
      json_extract(:s,'$.item.type') AS item, json_extract(:s,'$.item.text') AS text,
      json_extract(:s,'$.item.command') AS command, json_extract(:s,'$.item.aggregated_output') AS output,
      json_extract(:s,'$.item.exit_code') AS exit_code, json_extract(:s,'$.item.query') AS query,
      json_extract(:s,'$.item.server') AS server, json_extract(:s,'$.item.tool') AS tool,
      json_extract(:s,'$.item.message') AS item_message)SQL",
                 {{"s", line}}).at(0);
    if (e["jt"] != "object")
      return;
    const auto &type = e["type"];
    if (type == "system" && e["subtype"] == "init")
      out << "--- session " << clean(e["session"]) << (e["model"].empty() ? "" : " · " + clean(e["model"]))
          << " ---\n";
    else if (type == "assistant" || type == "user") {
      if (e["content_type"] == "text")
        out << (type == "user" ? "user: " : "") << clean(e["content"]) << '\n';
      for (auto &b : sql(R"SQL(SELECT json_extract(b.value,'$.type') AS kind,
          json_extract(b.value,'$.text') AS text, json_extract(b.value,'$.thinking') AS thinking,
          json_extract(b.value,'$.name') AS name,
          coalesce(json_extract(b.value,'$.input.command'), json_extract(b.value,'$.input.file_path'),
                   json_extract(b.value,'$.input.pattern'), json_extract(b.value,'$.input.url'),
                   json_extract(b.value,'$.input.query'), json_extract(b.value,'$.input.description'),
                   json_extract(b.value,'$.input')) AS detail,
          CASE json_type(b.value,'$.content') WHEN 'array' THEN
            (SELECT group_concat(json_extract(c.value,'$.text'), char(10))
             FROM json_each(b.value,'$.content') AS c WHERE c.type='object')
          ELSE json_extract(b.value,'$.content') END AS content,
          json_extract(b.value,'$.is_error') AS is_error
          FROM json_each(:s,'$.message.content') AS b WHERE b.type='object' ORDER BY b.key)SQL",
                         {{"s", line}})) {
        const auto &kind = b["kind"];
        if (kind == "text")
          out << (type == "user" ? "user: " : "") << clean(b["text"]) << "\n\n";
        else if (kind == "thinking" && !b["thinking"].empty())
          out << preview(b["thinking"], 2, 160, "  (thinking) ");
        else if (kind == "tool_use")
          out << "-> " << clean(b["name"]) << "  " << cut(clean(b["detail"]).substr(0, 4096), 160) << '\n';
        else if (kind == "tool_result")
          out << preview((b["is_error"] == "1" ? "error: " : "") + b["content"], 3, 160, "   | ");
      }
    } else if (type == "result")
      out << "--- finished (" << clean(e["subtype"]) << ")" << (e["turns"].empty() ? "" : " · " + e["turns"] + " turns")
          << (e["cost"].empty() ? "" : " · $" + cut(e["cost"], 8)) << " ---\n"
          << (e["is_error"] == "1" ? preview(e["result"], 5, 160, "error: ") : "");
    else if (type == "thread.started")
      out << "--- session " << clean(e["thread"]) << " ---\n";
    else if (type == "item.started" && e["item"] == "command_execution")
      out << "-> $ " << cut(clean(e["command"]), 160) << '\n';
    else if (type == "item.completed") {
      const auto &item = e["item"];
      if (item == "agent_message")
        out << clean(e["text"]) << "\n\n";
      else if (item == "reasoning")
        out << preview(e["text"], 2, 160, "  (thinking) ");
      else if (item == "command_execution")
        out << preview("exit " + e["exit_code"] + "\n" + e["output"], 4, 160, "   | ");
      else if (item == "file_change") {
        out << "-> changed";
        for (auto &c : sql("SELECT json_extract(value,'$.path') AS path FROM json_each(:s,'$.item.changes') "
                           "WHERE type='object'",
                           {{"s", line}}))
          out << ' ' << clean(c["path"]);
        out << '\n';
      } else if (item == "mcp_tool_call")
        out << "-> " << clean(e["server"]) << '.' << clean(e["tool"]) << '\n';
      else if (item == "web_search")
        out << "-> search " << cut(clean(e["query"]), 160) << '\n';
      else if (item == "error")
        out << preview(e["item_message"], 5, 160, "[error] ");
    } else if (type == "turn.failed" || type == "error")
      out << preview(e["error"].empty() ? e["message"] : e["error"], 5, 160, "[error] ");
  }
};
} // namespace

bool session_open(const string &run_label) {
  if (!label_ok(run_label))
    return false;
  int fd = ::open((home / "runs" / run_label / "attached").c_str(), O_RDONLY | O_NOFOLLOW | O_CLOEXEC);
  if (fd < 0)
    return false;
  bool busy = flock(fd, LOCK_EX | LOCK_NB) != 0 && errno == EWOULDBLOCK;
  close(fd);
  return busy;
}

int remote(const string &op, const Client &c, const Row &task, bool yes) {
  if (op == "watch")
    return watch(c, task);
  if (get(task, "worker") == "oracle")
    return oracle_attach(c, task, yes);
  return attach(task);
}

// hq _oracle open|watch PROJECT ID LABEL [--stop]
int oracle(Args input) {
  try {
    require(env("HQ_MAIL").empty(), "not available inside an HQ job");
    if (auto agent = getpwnam("hq-agent"); agent && agent->pw_uid == getuid())
      fail("run this as the HQ account, not as hq-agent");
    require(input.size() >= 5 && (input[1] == "open" || input[1] == "watch"),
            "usage: _oracle open|watch PROJECT ID LABEL [--stop]");
    const auto project = name(input[2]);
    const auto id = to_string(number(input[3]));
    const auto lab = label(input[4]);
    bool stop = false;
    for (size_t i = 5; i < input.size(); ++i) {
      require(input[1] == "open" && input[i] == "--stop" && !stop, "unexpected argument: " + input[i]);
      stop = true;
    }
    home = oracle_home(project);
    Server server(project, id, lab);
    require(fs::is_directory(server.run) && !fs::is_symlink(server.run),
            "run " + lab + " has no folder on this Oracle host");
    if (input[1] == "watch")
      return server.follow();
    struct sigaction action {};
    action.sa_handler = on_signal; // no SA_RESTART: waits wake up and continue
    sigemptyset(&action.sa_mask);
    for (int signal : {SIGHUP, SIGTERM, SIGINT})
      sigaction(signal, &action, nullptr);
    return server.open(stop);
  } catch (const std::exception &e) {
    if (!hangup)
      std::cerr << "hq on Oracle: " << e.what() << std::endl;
    return 1;
  }
}
} // namespace hq
