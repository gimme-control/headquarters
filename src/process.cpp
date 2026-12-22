#include "orc.hpp"
#include <cstring>
#include <fcntl.h>
#include <signal.h>
#include <spawn.h>
#include <poll.h>
#include <sys/syscall.h>
#include <sys/wait.h>
#include <unistd.h>
extern char **environ;

namespace orc {
struct Process::Impl {
  pid_t pid = -1;
  bool group = false;
  std::optional<int> result;
  Impl(const Args &args, const fs::path &cwd, const Environment &vars, const fs::path &out,
       const fs::path &in, bool tty, bool combine, int stream, bool foreground, const fs::path &error) {
    Args storage;
    for (auto e = environ; *e; ++e) {
      string item(*e);
      if (vars.contains("ORC_MAIL")) {
        // Job programs authenticate via their own home. Do not forward arbitrary
        // credentials, loader settings or SSH agent sockets from the coordinator.
        auto key = item.substr(0, item.find('='));
        static const Args allowed{"HOME", "USER", "LOGNAME", "SHELL", "PATH", "TERM", "LANG",
                                  "TZ", "COLORTERM", "CUDA_VISIBLE_DEVICES", "CUDA_HOME",
                                  "ORACLE_UNIT", "ORACLE_AGENT_HOME", "ORACLE_RESUME_HOURS",
                                  "GIT_CONFIG_NOSYSTEM", "GIT_CONFIG_GLOBAL"};
        if (std::find(allowed.begin(), allowed.end(), key) == allowed.end() &&
            !key.starts_with("LC_"))
          continue;
      }
      if (!vars.contains(item.substr(0, item.find('='))))
        storage.push_back(item);
    }
    for (auto &[key, value] : vars)
      storage.push_back(key + "=" + value);
    auto pointers = [](const Args &values) {
      std::vector<char *> v;
      for (auto &a : values)
        v.push_back(const_cast<char *>(a.c_str()));
      v.push_back(nullptr);
      return v;
    };
    auto argv = pointers(args), envp = pointers(storage);
    auto check = [](int err) {
      if (err)
        fail(strerror(err));
    };
    posix_spawn_file_actions_t actions;
    posix_spawnattr_t attr;
    check(posix_spawn_file_actions_init(&actions));
    check(posix_spawnattr_init(&attr));
    struct Cleanup {
      posix_spawn_file_actions_t &a;
      posix_spawnattr_t &b;
      ~Cleanup() {
        posix_spawn_file_actions_destroy(&a);
        posix_spawnattr_destroy(&b);
      }
    } cleanup{actions, attr};
    if (!tty || foreground) {
      group = true;
      check(posix_spawnattr_setpgroup(&attr, 0));
      check(posix_spawnattr_setflags(&attr, POSIX_SPAWN_SETPGROUP));
      if (foreground) {
        // Keep tmux's pane leader running while its foreground job is stopped.
        check(posix_spawn_file_actions_addtcsetpgrp_np(&actions, STDIN_FILENO));
      } else if (stream >= 0) {
        check(posix_spawn_file_actions_adddup2(&actions, stream, STDIN_FILENO));
        check(posix_spawn_file_actions_adddup2(&actions, stream, STDOUT_FILENO));
      } else {
        check(posix_spawn_file_actions_addopen(&actions, 0, in.empty() ? "/dev/null" : in.c_str(),
                                               O_RDONLY, 0));
        check(posix_spawn_file_actions_addopen(&actions, 1, out.c_str(),
                                               O_CREAT | O_TRUNC | O_WRONLY, 0600));
        if (combine)
          check(posix_spawn_file_actions_adddup2(&actions, 1, 2));
        else if (!error.empty())
          check(posix_spawn_file_actions_addopen(&actions, 2, error.c_str(),
                                                O_CREAT | O_TRUNC | O_WRONLY, 0600));
      }
    }
    check(posix_spawn_file_actions_addclosefrom_np(&actions, 3));
    check(posix_spawn_file_actions_addchdir_np(&actions, cwd.c_str()));
    int rc = posix_spawnp(&pid, args.front().c_str(), &actions, &attr, argv.data(), envp.data());
    if (rc)
      fail(args.front() + ": " + strerror(rc));
  }
  std::optional<int> poll(bool wait) {
    if (result)
      return result;
    // Keep the leader unreaped until its process group is cleaned up.
    if (group) {
      siginfo_t info{};
      while (waitid(P_PID, pid, &info, WEXITED | WNOWAIT | (wait ? 0 : WNOHANG)) < 0)
        if (errno != EINTR)
          fail(strerror(errno));
      if (!info.si_pid)
        return {};
      kill(-pid, SIGKILL);
    }
    int status = 0;
    pid_t rc;
    do {
      rc = waitpid(pid, &status, wait ? 0 : WNOHANG);
    } while (rc < 0 && errno == EINTR);
    if (!rc)
      return {};
    if (rc < 0)
      fail(strerror(errno));

    result = WIFEXITED(status) ? WEXITSTATUS(status) : 128 + WTERMSIG(status);
    return result;
  }
  ~Impl() {
    if (pid > 0 && !result) {
      kill(group ? -pid : pid, SIGKILL);
      while (waitpid(pid, nullptr, 0) < 0 && errno == EINTR) {
      }
    }
  }
};
Process::Process(const Args &args, const fs::path &cwd, const Environment &vars,
                 const fs::path &out, const fs::path &in, bool tty, bool combine, int stream,
                 bool foreground, const fs::path &error) {
  require(!args.empty() && !args.front().empty(), "missing executable");
  impl = std::make_unique<Impl>(args, cwd, vars, out, in, tty, combine, stream, foreground, error);
}
Process::~Process() = default;
std::optional<int> Process::poll() { return impl->poll(false); }
int Process::wait(const std::atomic_bool *cancel) {
  if (!cancel || impl->result)
    return *impl->poll(true);
  // Wake immediately on Git exit while bounding cancellation latency on hung hooks.
  struct Watch {
    int fd = -1;
    ~Watch() { if (fd >= 0) close(fd); }
  } watch;
#ifdef SYS_pidfd_open
  watch.fd = int(syscall(SYS_pidfd_open, impl->pid, 0));
#endif
  while (true) {
    if (auto result = poll())
      return *result;
    require(!*cancel, "Git subprocess interrupted, inspect worktree");
    if (watch.fd < 0) {
      std::this_thread::sleep_for(1ms);
      continue;
    }
    pollfd descriptor{watch.fd, POLLIN, 0};
    if (::poll(&descriptor, 1, 100) < 0 && errno != EINTR)
      fail(strerror(errno));
  }
}
void Process::pause(bool paused) {
  require(impl->group && !impl->result, "no active process group");
  if (kill(-impl->pid, paused ? SIGSTOP : SIGCONT) && errno != ESRCH)
    fail(strerror(errno));
}
void Process::terminate() {
  require(impl->group && !impl->result, "no active process group");
  kill(-impl->pid, SIGTERM);
}
int terminal(const Args &args) {
  return Process(args, fs::current_path(), {}, {}, {}, true).wait();
}
thread_local const std::atomic_bool *cancel_git = nullptr;
Result exec(const Args &args, const string &input) {
  fs::create_directories(home / "tmp");
  auto dir = home / "tmp" / nonce();
  require(fs::create_directory(dir), "cannot create scratch directory");
  struct Temp {
    fs::path path;
    ~Temp() {
      std::error_code ec;
      fs::remove_all(path, ec);
    }
  } temp{dir};
  auto out = dir / "out", in = dir / "in";
  if (!input.empty()) {
    std::ofstream f(in, std::ios::binary);
    f << input;
    f.close();
    require(bool(f), "cannot write input");
  }
  Process child(args, fs::current_path(), {{"GIT_TERMINAL_PROMPT", "0"}}, out,
                input.empty() ? fs::path{} : in, false, false, -1, false, dir / "err");
  auto code = child.wait(args.front() == "git" ? cancel_git : nullptr);
  auto size = fs::file_size(out);
  require(size <= 16777216, "command output too large");
  std::ifstream f(out, std::ios::binary);
  string result(size, 0);
  f.read(result.data(), result.size());
  require(bool(f), "cannot read command output");
  std::ifstream errors(dir / "err", std::ios::binary);
  string error(2048, 0);
  errors.read(error.data(), error.size());
  error.resize(errors.gcount());
  return {code, std::move(result), std::move(error)};
}
string checked(const Args &args) {
  auto r = exec(args);
  require(!r.code, args.front() + ": " + (r.error.empty() ? r.out : r.error).substr(0, 1000));
  while (!r.out.empty() && (r.out.back() == '\n' || r.out.back() == '\r'))
    r.out.pop_back();
  return r.out;
}
string git(const fs::path &repo, Args args) {
  Args cmd{"git", "-C", repo.string()};
  cmd.insert(cmd.end(), args.begin(), args.end());
  return checked(cmd);
}
} // namespace orc
