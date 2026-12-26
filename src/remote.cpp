// Reopen the conversation of an unattended job.
//
// For a job on this computer, `orc attach ID` stops the run if it is still going, lets
// scripts/laptop-job.sh open the session in the job's worktree and commits the changes.
//
// For a server job it runs `orc _oracle open PROJECT ID LABEL [--stop]` on Oracle
// over the SSH login from `orc login`. There orc
// holds the run's lock, lets scripts/oracle-job.sh open the session with
// the job's own restrictions, and saves the changes like a finished job's.
#include "orc.hpp"
#include <csignal>
#include <fcntl.h>
#include <sys/file.h>
#include <unistd.h>

namespace orc {
namespace {
volatile std::sig_atomic_t dropped = 0;

// Held on the run's folder while a session is open. maintenance.py takes it too.
struct Lock {
  int fd;
  bool held;
  explicit Lock(const string &label)
      : fd(::open((home / "runs" / name(label)).c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC)),
        held(fd >= 0 && !flock(fd, LOCK_EX | LOCK_NB)) {}
  Lock(const Lock &) = delete;
  ~Lock() {
    if (fd >= 0)
      close(fd);
  }
};

struct Session {
  string id, label;
  Client local;
  fs::path dir, copy;
  string worker = "oracle";
  Row resume{};

  Row task() {
    auto t = local.ask("show", {{"id", id}}).at(0);
    require(t["session"] == label && t["worker"] == worker, "job " + id + " now has another run. See orc show " + id);
    return t;
  }
  // Also tells the thread, because the connection may be gone.
  int result(const string &text, bool saved = true) {
    std::cout << text << std::endl;
    try {
      local.ask("send", {{"id", id}, {"body", text}});
    } catch (const std::exception &e) {
      std::cerr << "This was not added to the thread: " << e.what() << std::endl;
    }
    return saved ? 0 : 3;
  }
  // Only one agent may use the conversation and its files.
  bool idle(const string &units, int seconds) {
    for (int i = 0;; ++i) {
      if (checked({"systemctl", "list-units", "--plain", "--no-legend", "--no-pager", units}).empty())
        return true;
      if (i >= seconds * 2)
        return false;
      std::this_thread::sleep_for(500ms);
    }
  }
  bool close_session() {
    const string units = "orc-open-" + label + "-*";
    if (idle(units, 0))
      return true;
    exec({"sudo", "-n", "systemctl", "stop", units});
    return idle(units, 100);
  }
  void load() {
    resume.clear();
    std::ifstream file(dir / "resume.env");
    for (string line; std::getline(file, line);)
      if (auto at = line.find('='); at != string::npos)
        resume[line.substr(0, at)] = line.substr(at + 1); // the last one counts
  }
  void stop_run() {
    require(!resume["session"].empty(), "the agent has not started a session yet. Try again in a moment");
    std::cout << "Stopping the unattended run..." << std::endl;
    local.ask("stop", {{"id", id}});
    for (int i = 0; task()["run_status"] == "running"; ++i) {
      require(i < 240 && !dropped, "the run did not stop in time. See orc show " + id);
      std::this_thread::sleep_for(500ms);
    }
  }
  // Checked before stopping a run and again before opening it.
  void check(const Row &t) {
    load();
    const string branch = ". Its saved work is on branch " + t.at("branch");
    require(!resume["script"].empty() && resume["agent"] == t.at("agent"),
            "this run started before Orc could reopen Oracle jobs" + branch);
    require(!exec({"sudo", "-n", "-u", "orc-agent", "test", "-d", copy / "work"}).code,
            "the copy of this run was cleaned up" + branch);
  }
  int save(const string &branch) {
    const auto tree = dir / "work", patch = dir / "attach.patch";
    const string failed = "Changes from the Oracle session were NOT saved to " + branch + ": ";
    const string again = "\nThey are still in " + copy.string() + ". `orc attach " + id + "` tries again.";
    bool applied = false, changed = false;
    try {
      // The branch holds what was saved last, so only newer changes are left.
      const auto from = git(tree, {"rev-parse", "HEAD^{tree}"});
      Process script({"bash", resume["script"], "_save", label, from}, dir, {}, patch, {}, false, false, -1, false,
                     dir / "attach.err");
      if (script.wait()) {
        std::ifstream error(dir / "attach.err");
        fail(string(std::istreambuf_iterator<char>(error), {}).substr(0, 1000));
      }
      changed = fs::file_size(patch);
      if (changed) {
        require(git(tree, {"status", "--porcelain", "--untracked-files=all"}).empty(),
                "Orc's own checkout has other changes, in " + tree.string());
        git(tree, {"apply", "--index", "--whitespace=nowarn", patch});
        applied = true;
        commit_work(tree, branch, "Orc session for assignment " + id, true);
      }
    } catch (const std::exception &e) {
      if (applied)
        exec({"git", "-C", tree, "apply", "-R", "--index", "--whitespace=nowarn", patch});
      return result(failed + e.what() + again, false);
    }
    const string text = changed ? "Changes from the Oracle session were saved to " + branch
                                : "No new changes to save. " + branch + " has everything";
    // Push without new changes too, because an earlier push may have failed.
    const bool origin = !exec({"git", "-C", tree, "remote", "get-url", "origin"}).code;
    if (origin && !push_work(tree, branch, "HEAD"))
      return result(text + " on Oracle, but the push failed.", false);
    if (changed)
      return result(text + (origin ? " and pushed." : "."));
    std::cout << text << ".\n";
    return 0;
  }
  int open(bool stop) {
    Lock lock(label);
    require(lock.fd >= 0, "this server has no folder for that run");
    require(lock.held, "this run is already open in another session, or is being cleaned up");
    auto t = task();
    if (t["run_status"] == "running") {
      require(stop, "job " + id + " is running. Run orc attach " + id + " again");
      check(t);
      stop_run();
    }
    require(idle("orc-job-" + label + "-*", 60), "the agent is still shutting down. Try again in a moment");
    // We hold the lock, so an open session is left over from a helper that died.
    require(close_session(), "an earlier session of this run does not stop");
    t = task();
    require(t["run_status"] != "running" && t["status"] != "queued", "job " + id + " was started again");
    check(t);
    if (resume["session"].empty())
      std::cout << "This run has no conversation to reopen. Saving its files instead." << std::endl;
    else {
      std::cout << "Leave the session as usual, for example with /exit. Orc then saves your changes to " << t["branch"]
                << "." << std::endl;
      terminal({"bash", resume["script"], "_open", label, t["agent"], resume["session"], t["model"]});
    }
    const bool closed = close_session();
    fs::last_write_time(dir / "resume.env", fs::file_time_type::clock::now()); // the copy is kept from its last use
    if (!closed)
      return result("The session does not stop, so its changes were NOT saved. `orc attach " + id + "` tries again.",
                    false);
    return save(t["branch"]);
  }
};

// A closed terminal or dropped connection must still save the work.
void outlive_terminal() {
  struct sigaction action {};
  action.sa_handler = [](int) { dropped = 1; };
  for (int signal : {SIGHUP, SIGTERM, SIGINT})
    sigaction(signal, &action, nullptr);
  signal(SIGPIPE, SIG_IGN);
}
bool agreed(const string &id, const string &machine) {
  std::cout << "Job " << id << " is running unattended on " << machine << ". Attaching stops that run and reopens the same\n"
            << "conversation for you. It does not go on by itself afterwards.\n"
            << "To only watch: orc watch " << id << "\nStop it and open the session? [y/N] " << std::flush;
  string answer;
  std::getline(std::cin, answer);
  if (answer == "y" || answer == "Y" || answer == "yes")
    return true;
  std::cout << "Nothing changed.\n";
  return false;
}

int attach_laptop(const Client &c, Row t, bool yes) {
  const string id = t["id"], label = name(t["session"]), branch = t["branch"];
  Session s{id, label, c, home / "runs" / label, {}, t["worker"]};
  const auto tree = s.dir / "work";
  require(fs::is_directory(s.dir), "job " + id + " ran on another computer, " + s.worker + ". Run orc attach " + id + " there");
  require(fs::exists(tree / ".git"), "the files of this run were cleaned up. Its saved work is on branch " + branch);
  require(isatty(STDIN_FILENO) && isatty(STDOUT_FILENO), "attach needs a terminal");
  if (t["run_status"] == "running" && !yes && !agreed(id, "this computer"))
    return 1;
  outlive_terminal();
  Lock lock(label);
  require(lock.held, "this run is already open in another session, or is being cleaned up");
  s.load();
  if (s.task()["run_status"] == "running")
    s.stop_run();
  t = s.task();
  require(t["run_status"] != "running" && t["status"] != "queued", "job " + id + " was started again");
  s.load(); // the agent may have picked its session just before the end
  require(!s.resume["script"].empty() && !s.resume["session"].empty(),
          "this run has no conversation to reopen. Its saved work is on branch " + branch);
  const auto before = git(tree, {"rev-parse", "HEAD"});
  std::cout << "Leave the session as usual, for example with /exit. Orc then saves your changes to " << branch << "."
            << std::endl;
  terminal({"bash", s.resume["script"], "_open", tree, t["agent"], s.resume["session"], t["model"]});
  try {
    commit_work(tree, branch, "Orc session for assignment " + id, true);
    fs::last_write_time(s.dir / "resume.env", fs::file_time_type::clock::now());
  } catch (const std::exception &e) {
    return s.result("Changes from the session were NOT saved to " + branch + ": " + e.what() + "\nThey are still in " +
                    tree.string() + ". `orc attach " + id + "` tries again.", false);
  }
  if (git(tree, {"rev-parse", "HEAD"}) == before) {
    std::cout << "No new changes to save. " << branch << " has everything.\n";
    return 0;
  }
  return s.result("Changes from the session were saved to " + branch + ".");
}

int attach_oracle(const Client &c, Row t, bool yes) {
  const string id = t["id"];
  require(!t["session"].empty(), "no live run");
  const auto login = server();
  require(!login.empty(), "not logged in");
  require(isatty(STDIN_FILENO) && isatty(STDOUT_FILENO), "attach needs a terminal");
  const bool running = t["run_status"] == "running";
  if (running && !yes && !agreed(id, "Oracle"))
    return 1;
  // Every word is a checked name or number, so the remote shell has nothing to interpret.
  Args cmd{"ssh", "-t", "-oServerAliveInterval=15", "--", login, ".local/bin/orc", "_oracle", "open",
           name(c.project), id, name(t["session"])};
  if (running)
    cmd.push_back("--stop");
  const int rc = terminal(cmd);
  if (rc == 255)
    std::cerr << "The connection to " << login << " failed or dropped. If the session was open, Oracle closes it,\n"
              << "saves its changes and says so in orc thread " << id << ".\n";
  return rc;
}
} // namespace

// Jobs that `orc attach` stops and reopens. Other workers' jobs have a terminal, or nothing.
bool reopens(const Row &t) {
  return t.at("interactive") != "1" && (t.at("worker") == "oracle" || t.at("worker").starts_with("laptop-"));
}
bool session_open(const string &label) {
  Lock lock(label);
  return lock.fd >= 0 && !lock.held;
}

int attach(const Client &c, const Row &t, bool yes, bool watch) {
  const bool chat = t.contains("policy") && t.at("policy") == "chat";
  // After an interruption the private Oracle copy can still contain unsaved edits.
  if (chat && !watch && t.at("worker") == "oracle" &&
      (t.at("run_status") == "stopped" || t.at("run_status") == "failed"))
    return attach_oracle(c, t, false);
  if (chat)
    require(t.at("run_status") == "running", "chat is not running, see orc show " + t.at("id"));
  if (chat && t.at("worker") == "oracle" && !c.host.empty()) {
    require(hosted(c), "use the server from orc login to open this chat");
    return terminal({"ssh", "-tt", "-oServerAliveInterval=15", "--", c.host, ".local/bin/orc", "_oracle",
                     watch ? "watch" : "attach", project_name(c.project), to_string(number(t.at("id"))),
                     name(t.at("session"))});
  }
  if (!watch && reopens(t))
    return t.at("worker") == "oracle" ? attach_oracle(c, t, yes) : attach_laptop(c, t, yes);
  require(t.at("run_status") == "running", "no live run");
  require(t.at("interactive") == "1", "headless run");
  auto label = name(t.at("session"));
  Args cmd{"tmux", "-L", label, "attach-session", "-t", "=" + label};
  if (watch)
    cmd.push_back("-r"); // read-only, so no key reaches the job
  const auto alias = env("ORC_ATTACH"), prefix = t.at("worker") + "=";
  auto host = t.at("host");
  // Installed laptop workers poll out and have no public hostname. Only use a
  // route explicitly supplied on this client, never one guessed from the job.
  if (chat && host.empty() && t.at("worker").starts_with("laptop-") && alias.starts_with(prefix))
    host = name(alias.substr(prefix.size()));
  if (!host.empty() && alias != "local") {
    require(alias == prefix + host, "remote attach requires trusted ORC_ATTACH=WORKER=ALIAS");
    cmd.insert(cmd.begin(), {"ssh", "-tt", name(host)});
  } else if (chat) {
    // The claim precedes checkout and tmux startup. Wait here, on the machine
    // hosting the terminal, so a remote client needs only one SSH connection.
    const auto dir = home / "runs" / label;
    for (int i = 0; !fs::exists(dir / "ready"); ++i) {
      require(i < 150 && !fs::exists(dir / "result"),
              "chat terminal unavailable on this machine, see orc show " + t.at("id"));
      std::this_thread::sleep_for(100ms);
    }
  }
  return terminal(cmd);
}

// The Oracle end: _oracle open PROJECT ID LABEL [--stop]
int oracle(Args input) {
  require(env("ORC_MAIL").empty(), "not available inside a job");
  const bool stop = input.size() == 6 && input[5] == "--stop";
  const bool live = input.size() == 5 && (input[1] == "attach" || input[1] == "watch");
  require(live || ((input.size() == 5 || stop) && input[1] == "open"), "invalid Oracle session request");
  const auto project = name(input[2]), id = to_string(number(input[3])), label = name(input[4]);
  home = project_home(project);
  require(fs::is_directory(home), "this server does not have project " + project);
  Session s{id, label, {"", project, "", ""}, home / "runs" / label,
            fs::path(env("ORACLE_AGENT_HOME", "/var/lib/orc-agent")) / "jobs" / label};
  if (live) {
    const auto task = s.task();
    require(task.at("policy") == "chat", "not a chat");
    return attach(s.local, task, false, input[1] == "watch");
  }
  outlive_terminal();
  s.task();
  return s.open(stop);
}
} // namespace orc
