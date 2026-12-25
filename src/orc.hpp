#pragma once
#include <algorithm>
#include <atomic>
#include <charconv>
#include <chrono>
#include <ctime>
#include <filesystem>
#include <fstream>
#include <iostream>
#include <map>
#include <memory>
#include <mutex>
#include <optional>
#include <sstream>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

namespace orc {
namespace fs = std::filesystem;
using namespace std::chrono_literals;
using std::string;
using Args = std::vector<string>;
using Row = std::map<string, string>;
using Rows = std::vector<Row>;
using std::to_string;
inline constexpr size_t log_batch = 128 * 1024;
[[noreturn]] inline void fail(const string &msg) { throw std::runtime_error(msg); }
// The coordinator cannot be reached right now. Ask again later.
struct Offline : std::runtime_error {
  using std::runtime_error::runtime_error;
};
// The coordinator answered that this attempt is over, for example after a retry.
struct Superseded : std::runtime_error {
  using std::runtime_error::runtime_error;
};
inline const string superseded = "invalid or expired run";
inline void require(bool valid, const string &msg) {
  if (!valid)
    fail(msg);
}
inline int number(const string &s, int min = 1, int max = 2147483647) {
  int n = 0;
  auto end = s.data() + s.size();
  auto [p, ec] = std::from_chars(s.data(), end, n);
  require(ec == std::errc{} && p == end && n >= min && n <= max, "invalid number: " + s);
  return n;
}
inline string env(const char *key, string fallback = {}) {
  auto v = std::getenv(key);
  return v && *v ? v : fallback;
}
inline string name(string s) {
  require(!s.empty() && s.size() <= 128 && s.front() != '-' &&
              s.find_first_not_of(
                  "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_-.@") ==
                  string::npos,
          "invalid name: " + s);
  return s;
}
inline string project_name(const string &s) {
  // Project names also become individual directory and route components.
  require(s != "." && s != "..", "invalid name: " + s);
  return name(s);
}
inline Row build_info() {
  return {{"version", ORC_VERSION}, {"revision", ORC_REVISION}, {"protocol", "1"},
          {"features", "machine,github,drain,events,tail,request_id,status,history_limit,chat"}};
}
struct Options {
  Args args, cmd;
  explicit Options(Args input);
  string get(const string &key, string fallback = {});
  bool flag(const string &key);
  string pop();
  void done() const;
};
struct Client {
  string host, project, token, worker;
  Rows ask(string op, Row data = {}) const;
};
extern fs::path home, exe;
string quote(const string &);
string json(const Row &);
string json(const Rows &);
Row parse(const string &);
Rows parse_rows(const string &);
Rows dispatch(Row req, const string &restricted_worker = {});
void serve(const string &, const string &);
string hex(const string &);
string decode(const string &);
string nonce();
struct Result {
  int code;
  string out, error;
};
// The execution thread owns this pointer only while supervising one attempt.
extern thread_local const std::atomic_bool *cancel_git;
Result exec(const Args &, const string &input = {});
string checked(const Args &);
string git(const fs::path &, Args);
int terminal(const Args &);
Rows exchange_ssh(const string &host, const string &project, const string &op, const string &request);
using Environment = std::map<string, string>;
class Process {
  struct Impl;
  std::unique_ptr<Impl> impl;

public:
  Process(const Args &, const fs::path &cwd, const Environment &, const fs::path &output,
          const fs::path &input = {}, bool interactive = false, bool combine = true,
          int stream = -1, bool foreground = false, const fs::path &error = {});
  ~Process();
  Process(const Process &) = delete;
  std::optional<int> poll();
  int wait(const std::atomic_bool *cancel = nullptr);
  void pause(bool);
  void terminate();
};
// What tmux reports about a job's terminal.
struct Screen {
  bool dead = false, attached = false;
  std::time_t last_attached = 0, activity = 0;
  int pid = 0;
};
// Follows the turns of one interactive agent session. See turn.cpp.
class Turns {
  string agent;
  fs::path dir;
  string prompt, thread, error;
  fs::path history;
  std::time_t ended = 0, scanned = 0;
  int pending = 0;
  bool confirmed = false;

public:
  bool done = false;
  string message;
  Turns(string agent, const fs::path &folder, string prompt);
  void prepare(Args &, Environment &) const;
  void poll();
  bool finished(const Screen &, bool visited);
  bool question() const;
  string failure() const, reopen() const;
};
Row turn_event(const string &payload);
int record(Args);
void worker(Client, Options);
int pane(Args);
// Commits everything in a job's checkout, on that job's branch only. A rescue
// keeps unfinished work, so it skips repository hooks and signing.
void commit_work(const fs::path &tree, const string &branch, const string &message, bool rescue = false);
bool push_work(const fs::path &tree, const string &branch, const string &commit);
// The server from `orc login`. See server.cpp.
string server();
bool hosted(const Client &);
fs::path project_home(const string &project);
int login(const string &host);
string first_commit();
void host_project(const string &project);
void send_commit(const string &project, const string &commit);
void fetch_branch(const Client &, const string &branch);
bool work_here(const string &project, const string &host);
int diff(const Client &, const Row &task, bool stat);
string merge(const Client &, const Row &task, const string &title);
string unmerged(const Row &task);
int attach(const Client &, const Row &task, bool yes, bool watch);
int oracle(Args);
bool session_open(const string &label);
bool reopens(const Row &t);
} // namespace orc
