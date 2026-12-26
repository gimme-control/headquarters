#include "orc.hpp"
#include <cerrno>
#include <cstring>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>

namespace orc {
namespace {
using Clock = std::chrono::steady_clock;

struct Socket {
  int fd = -1;
  ~Socket() {
    if (fd >= 0)
      close(fd);
  }
};

// One ordered request stream per calling thread. The lease monitor can still
// exchange heartbeats while the worker is sending a large log.
class Channel {
  Socket local;
  std::unique_ptr<Process> child;

  void ready(short events, Clock::time_point deadline) const {
    for (;;) {
      auto left = std::chrono::ceil<std::chrono::milliseconds>(deadline - Clock::now());
      require(left.count() > 0, "SSH coordinator timed out");
      pollfd fd{local.fd, events, 0};
      int n = poll(&fd, 1, static_cast<int>(left.count()));
      if (n < 0 && errno == EINTR)
        continue;
      require(n != 0, "SSH coordinator timed out");
      require(n > 0 && (fd.revents & events), "SSH coordinator disconnected");
      return;
    }
  }

public:
  const string host, project;
  Channel(const string &alias, const string &p) : host(name(alias)), project(name(p)) {
    int pair[2];
    if (socketpair(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0, pair))
      fail(strerror(errno));
    local.fd = pair[0];
    Socket remote{pair[1]};
    auto args = ssh();
    args.insert(args.end(), {"-T", host, ".local/bin/orc", "serve", "--project", project});
    child = std::make_unique<Process>(args, fs::current_path(), Environment{}, fs::path{},
                                      fs::path{}, false, false, remote.fd);
  }
  ~Channel() {
    shutdown(local.fd, SHUT_WR);
    // Give ssh a bounded chance to send EOF before the process guard reaps it.
    pollfd fd{local.fd, POLLIN, 0};
    poll(&fd, 1, 50);
  }

  string exchange(const string &request) {
    auto deadline = Clock::now() + 25s;
    for (size_t i = 0; i < request.size();) {
      ready(POLLOUT, deadline);
      auto n = send(local.fd, request.data() + i, request.size() - i, MSG_NOSIGNAL | MSG_DONTWAIT);
      if (n < 0 && (errno == EINTR || errno == EAGAIN))
        continue;
      require(n > 0, "SSH request interrupted");
      i += size_t(n);
    }
    string line;
    char bytes[32768];
    for (;;) {
      ready(POLLIN, deadline);
      auto n = recv(local.fd, bytes, sizeof(bytes), MSG_DONTWAIT);
      if (n < 0 && (errno == EINTR || errno == EAGAIN))
        continue;
      require(n > 0, "SSH response interrupted");
      require(line.size() + size_t(n) <= 16 * 1024 * 1024, "oversized SSH response");
      line.append(bytes, size_t(n));
      if (auto newline = line.find('\n', line.size() - n); newline != string::npos) {
        require(newline + 1 == line.size(), "unexpected data after SSH response");
        return line;
      }
    }
  }
};
} // namespace

bool share_ssh = true;
Args ssh() {
  Args args{"ssh", "-oBatchMode=yes", "-oConnectTimeout=5", "-oServerAliveInterval=5", "-oServerAliveCountMax=2"};
  // ssh needs a short path for its socket. What a job starts ends with that job.
  const auto path = home.string() + "/ssh-%C";
  if (share_ssh && path.size() <= 50 && path.find(' ') == string::npos && env("ORC_MAIL").empty())
    args.insert(args.end(), {"-oControlMaster=auto", "-oControlPersist=30", "-oControlPath=" + path});
  return args;
}

Rows exchange_ssh(const string &host, const string &project, const string &op, const string &request) {
  thread_local std::unique_ptr<Channel> channel;
  if (channel && (channel->host != host || channel->project != project))
    channel.reset();
  try {
    // Only an error the coordinator wrote itself is an answer. Anything else,
    // garbage included, says nothing about the job.
    Row refused;
    Rows rows;
    try {
      if (!channel)
        channel = std::make_unique<Channel>(host, project);
      auto response = channel->exchange(request);
      if (response.front() == '{')
        refused = {{"error", parse(response).at("error")}};
      else
        rows = parse_rows(response);
    } catch (const std::exception &e) {
      throw Offline(e.what());
    }
    if (!refused.empty()) {
      if (refused["error"] == superseded)
        throw Superseded(superseded);
      fail(refused["error"]);
    }
    if (op == "claim") {
      require(rows.size() <= 1, "invalid claim response");
      if (!rows.empty()) {
        const auto &job = rows.front();
        for (auto key : {"id", "run", "session", "branch", "base", "mail", "token", "prompt"})
          require(!job.at(key).empty(), "incomplete claim response");
        auto label = name(job.at("session"));
        require(label.starts_with("orc-") && job.at("branch") == "orc/" + label, "invalid session");
      }
    }
    if (op == "beat" || op == "finish")
      require(rows.size() == 1 && rows[0].contains("status"), "invalid run response");
    return rows;
  } catch (...) {
    // The operation may already have committed, so it is never replayed here.
    // Heartbeats, log chunks and results are safe to repeat, and callers do.
    channel.reset();
    throw;
  }
}
} // namespace orc
