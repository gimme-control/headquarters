#include "orc.hpp"
#include <unistd.h>

// Learn from the agent itself when an interactive turn has ended. Everything is
// passed to this one session, no user or project configuration is written.
namespace orc {
namespace {
std::time_t now() { return std::time(nullptr); }
string shell(const string &s) {
  string out = "'";
  for (char c : s)
    out += c == '\'' ? string("'\\''") : string(1, c);
  return out + "'";
}
string trim(const string &s) {
  auto a = s.find_first_not_of(" \t\r\n");
  return a == string::npos ? "" : s.substr(a, s.find_last_not_of(" \t\r\n") - a + 1);
}
// The private OpenCode server loads this. It reports the same rows as record().
const char *plugin = R"JS(import fs from "node:fs"
export default {
  id: "orc-turn",
  setup(ctx) {
    const dir = ctx.options.dir
    const active = new Set()
    let main, count = 0, last = {}, text = {}
    const send = (row) => {
      const file = `${dir}/${String(Date.now()).padStart(14, "0")}000000-${String(++count).padStart(9, "0")}`
      fs.writeFileSync(file + ".tmp", JSON.stringify(row))
      fs.renameSync(file + ".tmp", file)
    }
    const stop = () => send({ ...last, pending: String(active.size) })
    const run = async () => {
      for await (const { type, data } of ctx.event.subscribe()) {
        const id = data?.sessionID
        if (type === "session.text.ended") text[id] = data.text
        else if (type === "session.execution.started") {
          main ??= id
          active.add(id)
          if (id === main) send({ event: "busy" })
        } else if (/^session\.execution\.(succeeded|failed|interrupted)$/.test(type)) {
          active.delete(id)
          if (id === main) {
            if (type.endsWith("interrupted")) last = { event: "busy" }
            else if (type.endsWith("failed"))
              last = { event: "error", session: id, error: "unknown",
                       message: String(data.error?.message ?? JSON.stringify(data.error) ?? "") }
            else last = { event: "stop", session: id, message: (text[id] ?? "").replaceAll("\0", "") }
          }
          if (!active.has(main) && last.event) stop()
        }
      }
    }
    run().catch(() => {})
  },
}
)JS";

// Codex appends every turn of a thread to its rollout file. notify reports only
// successful ends, so this shows failures and later turns that are still running.
// Look up a known thread, or else the first one started in this worktree.
fs::path rollout(const string &thread, const fs::path &work) {
  fs::path found;
  std::error_code ec;
  const auto recent = fs::last_write_time(work.parent_path() / "argv", ec);
  for (fs::recursive_directory_iterator it(env("HOME") + "/.codex/sessions", ec), end;
       !ec && it != end; it.increment(ec)) {
    auto &file = it->path();
    if (file.extension() != ".jsonl")
      continue;
    if (!thread.empty()) {
      if (file.stem().string().ends_with(thread))
        return file;
      continue;
    }
    std::error_code gone;
    if (it->last_write_time(gone) < recent || gone)
      continue;
    std::ifstream in(file);
    string line;
    std::getline(in, line);
    if (line.find("\"cwd\":" + quote(work)) != string::npos &&
        (found.empty() || file.filename() < found.filename()))
      found = file;
  }
  return found;
}
// The newest start or end of a turn. Quotes inside messages are escaped, so
// text can never match these keys.
string last_turn(const fs::path &file) {
  std::ifstream in(file);
  string line, last;
  while (std::getline(in, line))
    for (auto kind : {"task_started", "task_complete", "turn_aborted"})
      if (line.find(string("\"payload\":{\"type\":\"") + kind + "\"") != string::npos)
        last = line;
  return last;
}

// Codex and OpenCode run each command in a session of its own. Their helpers,
// such as MCP servers, stay in the terminal's session. OpenCode's private server
// and PTY host do not, but both keep the prefix given here in their name.
bool background_commands(int root, const string &helpers) {
  struct Info { int parent, session; char state; string name; };
  std::map<int, Info> all;
  std::error_code ec;
  for (fs::directory_iterator it("/proc", ec), end; !ec && it != end; it.increment(ec)) {
    auto pid = it->path().filename().string();
    if (pid.find_first_not_of("0123456789") != string::npos)
      continue;
    std::ifstream in(it->path() / "stat");
    string stat;
    std::getline(in, stat);
    auto close = stat.rfind(')');
    if (close == string::npos)
      continue;
    std::istringstream rest(stat.substr(close + 1));
    Info info{};
    int group;
    info.name = stat.substr(stat.find('(') + 1, close - stat.find('(') - 1);
    if (rest >> info.state >> info.parent >> group >> info.session)
      all[std::stoi(pid)] = info;
  }
  if (!all.contains(root))
    return false;
  const int session = all[root].session;
  for (auto &[pid, info] : all) {
    if (info.session == session || info.state == 'Z')
      continue;
    if (!helpers.empty() && info.name.starts_with(helpers))
      continue;
    int up = info.parent;
    for (int depth = 0; up > 1 && up != root && depth < 64 && all.contains(up); ++depth)
      up = all[up].parent;
    if (up == root)
      return true;
  }
  return false;
}
} // namespace

Turns::Turns(string kind, const fs::path &folder, string text)
    : agent(std::move(kind)), dir(folder / "turns"), prompt(trim(text)) {
  fs::create_directories(dir);
}

void Turns::prepare(Args &args, Environment &vars) const {
  Args extra;
  size_t at = 1;
  if (agent == "claude") {
    auto hook = [&](const string &event, const string &matcher = {}) {
      return quote(event) + ":[{" + (matcher.empty() ? "" : "\"matcher\":" + quote(matcher) + ",") +
             "\"hooks\":[" +
             json(Row{{"type", "command"},
                      {"command", "exec " + shell(exe) + " _turn " + shell(dir)}}) + "]}]";
    };
    // Hooks from every settings level run together, so the user's own still apply.
    auto file = dir.parent_path() / "claude-settings.json";
    std::ofstream out(file);
    out << "{\"hooks\":{" << hook("Stop") << "," << hook("StopFailure") << ","
        << hook("UserPromptSubmit") << "," << hook("PreToolUse") << ","
        << hook("Notification", "idle_prompt") << "}}\n";
    out.close();
    require(bool(out), "cannot write Claude session settings");
    extra = {"--settings", file};
  } else if (agent == "codex") {
    // A shared background server would run commands outside this terminal.
    extra = {"--no-daemon", "-c",
             "notify=[" + quote(exe) + ",\"_turn\"," + quote(dir) + "]"};
  } else {
    auto folder = dir.parent_path() / "orc-turn";
    fs::create_directories(folder);
    std::ofstream(folder / "package.json")
        << R"({"name":"orc-turn","version":"1.0.0","type":"module","main":"index.js","exports":{".":"./index.js"}})";
    std::ofstream out(folder / "index.js");
    out << plugin;
    out.close();
    require(bool(out), "cannot write OpenCode session plugin");
    vars["OPENCODE_CONFIG_CONTENT"] = "{\"plugins\":[{\"package\":" + quote(folder) +
                                      ",\"options\":{\"dir\":" + quote(dir) + "}}]}";
    extra = {"--standalone"};
    if (args.size() > 1 && args[1] == "mini")
      at = 2;
  }
  args.insert(args.begin() + at, extra.begin(), extra.end());
}

void Turns::poll() {
  std::vector<fs::path> files;
  for (auto &entry : fs::directory_iterator(dir))
    if (entry.path().extension() != ".tmp")
      files.push_back(entry.path());
  std::sort(files.begin(), files.end());
  for (auto &file : files) {
    std::ifstream in(file, std::ios::binary);
    string text((std::istreambuf_iterator<char>(in)), {});
    fs::remove(file);
    Row row;
    try {
      row = parse(text);
    } catch (const std::exception &) {
      continue;
    }
    auto &event = row["event"];
    if (event == "idle") {
      confirmed = true;
      continue;
    }
    if (agent == "codex") {
      // notify also fires for hidden threads, such as the one naming the task.
      if (thread.empty() && trim(row["prompt"]) == prompt)
        thread = row["session"];
      if (thread.empty() || row["session"] != thread)
        continue;
    }
    confirmed = false;
    ended = now();
    pending = event == "busy" ? 0 : number(row["pending"].empty() ? "0" : row["pending"], 0);
    done = event == "stop" || event == "error";
    error = event == "error" ? (row["error"].empty() ? "unknown" : row["error"]) : "";
    message = done ? row["message"] : "";
    if (!row["session"].empty())
      thread = row["session"];
  }
  if (agent != "codex" || now() - scanned < 5)
    return;
  scanned = now();
  if (history.empty())
    history = rollout(thread, dir.parent_path() / "work");
  if (history.empty())
    return;
  auto stem = history.stem().string();
  if (thread.empty() && stem.size() > 36)
    thread = stem.substr(stem.size() - 36);
  auto row = turn_event(last_turn(history));
  if (row["event"] != "error" || (done && !error.empty()))
    return;
  done = true;
  ended = now();
  pending = 0;
  message = row["message"];
  auto has = [&](const char *text) { return message.find(text) != string::npos; };
  error = has("401 Unauthorized") ? "authentication_failed"
          : has("429 Too Many") || has("usage limit") ? "rate_limit" : "unknown";
}

bool Turns::finished(const Screen &screen, bool visited) {
  constexpr int settle = 3;
  if (!done || pending || screen.attached || now() - ended < settle)
    return false;
  // A user's own Stop hook may still run and send the agent back to work. The
  // terminal animates meanwhile. Claude's idle notice overrides a busy status line.
  if (now() - screen.activity < settle && !confirmed && (agent == "claude" || now() - ended < 60))
    return false;
  if (agent == "claude")
    return true;
  if (background_commands(screen.pid, agent == "opencode" ? agent : ""))
    return false;
  if (agent == "codex") {
    // Without the file, only a session nobody could type into is certain.
    if (history.empty())
      return !visited;
    auto event = turn_event(last_turn(history)).at("event");
    return event == (error.empty() ? "stop" : "error");
  }
  return true;
}

// A guess from the text. Agents that really block on an answer use a question
// tool, which keeps the turn open and never gets here.
bool Turns::question() const {
  auto end = message.find_last_not_of(" \t\r\n*_`\"')");
  return done && error.empty() && end != string::npos && message[end] == '?';
}

string Turns::failure() const {
  if (error.empty())
    return "";
  // The coordinator recognizes these texts and backs off this provider.
  if (error == "rate_limit")
    return "exit 1: provider rate limit, wait before retry";
  if (error == "authentication_failed")
    return "exit 1: provider authentication failed, check credentials before retry";
  return agent + " stopped on an error (" + error + ")";
}

string Turns::reopen() const {
  if (thread.empty())
    return "";
  return agent == "claude"  ? "claude --resume " + thread
         : agent == "codex" ? "codex resume " + thread
                            : "opencode mini --session " + thread;
}

// Hook side. An agent must never notice a failure here, so nothing is printed.
int record(Args input) {
  try {
    require(input.size() >= 2, "missing folder");
    string payload;
    if (input.size() > 2)
      payload = input[2];
    else
      payload.assign(std::istreambuf_iterator<char>(std::cin), {});
    auto row = turn_event(payload);
    if (row.at("event").empty())
      return 0;
    auto stamp = to_string(std::chrono::duration_cast<std::chrono::nanoseconds>(
                               std::chrono::system_clock::now().time_since_epoch()).count());
    auto file = fs::path(input[1]) / (string(20 - std::min<size_t>(20, stamp.size()), '0') + stamp +
                                      "-" + to_string(getpid()));
    auto tmp = file;
    tmp += ".tmp";
    std::ofstream out(tmp, std::ios::binary);
    out << json(row);
    out.close();
    if (out)
      fs::rename(tmp, file);
  } catch (const std::exception &) {
  }
  return 0;
}
} // namespace orc
