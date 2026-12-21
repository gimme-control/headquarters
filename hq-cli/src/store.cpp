#include "hq.hpp"
#include <sqlite3.h>

namespace hq {
namespace {
class DB {
  sqlite3 *db = nullptr;

public:
  explicit DB(string path = ":memory:") {
    if (sqlite3_open(path.c_str(), &db) != SQLITE_OK) {
      string msg = sqlite3_errmsg(db);
      sqlite3_close(db);
      fail(msg);
    }
    sqlite3_busy_timeout(db, 10000);
  }
  DB(const DB &) = delete;
  ~DB() { sqlite3_close(db); }
  void script(const char *sql) {
    if (sqlite3_exec(db, sql, nullptr, nullptr, nullptr) != SQLITE_OK)
      fail(sqlite3_errmsg(db));
  }
  Rows query(const string &sql, const Row &values = {}) {
    sqlite3_stmt *stmt = nullptr;
    if (sqlite3_prepare_v2(db, sql.c_str(), -1, &stmt, nullptr) != SQLITE_OK)
      fail(sqlite3_errmsg(db));
    std::unique_ptr<sqlite3_stmt, decltype(&sqlite3_finalize)> guard(stmt, sqlite3_finalize);
    for (int i = 1; i <= sqlite3_bind_parameter_count(stmt); ++i) {
      auto &value = values.at(sqlite3_bind_parameter_name(stmt, i) + 1);
      if (sqlite3_bind_text(stmt, i, value.data(), int(value.size()), SQLITE_STATIC) != SQLITE_OK)
        fail("binding failed");
    }
    Rows rows;
    for (;;) {
      int rc = sqlite3_step(stmt);
      if (rc == SQLITE_DONE)
        return rows;
      if (rc != SQLITE_ROW)
        fail(sqlite3_errmsg(db));
      Row row;
      for (int i = 0; i < sqlite3_column_count(stmt); ++i) {
        auto data = reinterpret_cast<const char *>(sqlite3_column_text(stmt, i));
        row[sqlite3_column_name(stmt, i)] = data ? string(data, sqlite3_column_bytes(stmt, i)) : "";
      }
      rows.push_back(std::move(row));
    }
  }
};
DB &codec() {
  thread_local DB db;
  return db;
}
const char *schema = R"SQL(
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
BEGIN IMMEDIATE;
CREATE TABLE IF NOT EXISTS projects(name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS workers(
 name TEXT PRIMARY KEY, project TEXT, agent TEXT, tags TEXT, slots INTEGER, host TEXT,
 interactive INTEGER, seen INTEGER);
CREATE TABLE IF NOT EXISTS tasks(
 id INTEGER PRIMARY KEY,project TEXT NOT NULL REFERENCES projects(name),
 private INTEGER,prompt TEXT NOT NULL,agent TEXT NOT NULL,tags TEXT NOT NULL,base TEXT NOT NULL,
 status TEXT DEFAULT 'queued',memo TEXT DEFAULT '',explicit INTEGER DEFAULT 0,current INTEGER,created INTEGER DEFAULT(CAST(strftime('%s','now') AS INTEGER)));
CREATE INDEX IF NOT EXISTS queue ON tasks(project,agent,status,id);
CREATE TABLE IF NOT EXISTS runs(
 id INTEGER PRIMARY KEY,task INTEGER REFERENCES tasks(id),worker TEXT,host TEXT,
 interactive INTEGER,branch TEXT,session TEXT,mail TEXT UNIQUE,token TEXT UNIQUE,status TEXT,
 started INTEGER DEFAULT(CAST(strftime('%s','now') AS INTEGER)),expires INTEGER,finished INTEGER,detail TEXT DEFAULT '');
CREATE INDEX IF NOT EXISTS lease ON runs(status,expires);
CREATE INDEX IF NOT EXISTS capacity ON runs(worker,status);
CREATE INDEX IF NOT EXISTS attempts ON runs(task,id);
CREATE TABLE IF NOT EXISTS messages(
 id INTEGER PRIMARY KEY,task INTEGER REFERENCES tasks(id),sender TEXT,body TEXT,created INTEGER DEFAULT(CAST(strftime('%s','now') AS INTEGER)));
CREATE INDEX IF NOT EXISTS thread ON messages(task,id);
CREATE TABLE IF NOT EXISTS logs(
 id INTEGER PRIMARY KEY,run INTEGER REFERENCES runs(id),chunk TEXT,offset INTEGER,UNIQUE(run,offset));
CREATE INDEX IF NOT EXISTS log_page ON logs(run,id);
PRAGMA user_version=2;
COMMIT;
)SQL";

DB &database() {
  thread_local auto db = [] {
    fs::create_directories(home);
    auto d = std::make_unique<DB>((home / "hq.sqlite3").string());
    auto version = d->query("pragma user_version")[0].at("user_version");
    if (version == "0")
      d->script(schema);
    else
      require(version == "2", "unsupported database version");
    d->script("PRAGMA foreign_keys=ON;");
    return d;
  }();
  return *db;
}
string quote(const string &s) {
  const char *hex = "0123456789abcdef";
  string out = "\"";
  out.reserve(s.size() + 2);
  for (unsigned char c : s) {
    if (c == '"' || c == '\\')
      out += '\\';
    if (c < 32) {
      out += "\\u00";
      out += hex[c / 16];
      out += hex[c % 16];
    } else
      out += char(c);
  }
  return out + '"';
}
void tags(const string &s) {
  if (s.empty())
    return;
  size_t i = 0;
  while (true) {
    auto end = s.find(',', i);
    name(s.substr(i, end - i));
    if (end == string::npos)
      return;
    i = end + 1;
  }
}
void commit(const string &s) {
  require((s.size() == 40 || s.size() == 64) &&
              s.find_first_not_of("0123456789abcdef") == string::npos,
          "invalid commit");
}
const string view =
    R"SQL(SELECT t.id,t.project,t.prompt,t.status,t.memo,t.agent,t.tags,t.base,t.created,
 r.id AS run,r.worker,r.branch,r.host,r.session,r.interactive,r.detail,r.status AS run_status
 FROM tasks t LEFT JOIN runs r ON r.id=t.current )SQL";
void expire(DB &db) {
  // Use the exact set of expired attempts even if the second changes mid-transaction.
  auto lost = db.query(
      "UPDATE runs SET status='lost',detail='Lease expired. Inspect before retry.',"
      "finished=CAST(strftime('%s','now') AS INTEGER) WHERE status='running' AND expires<=CAST(strftime('%s','now') AS INTEGER) RETURNING task,id");
  for (const auto &run : lost)
    db.query(
        "UPDATE tasks SET status='lost',memo=CASE WHEN status='blocked' OR memo='' "
        "THEN 'Lease expired. Inspect before retry.' ELSE memo END WHERE id=:task AND current=:id",
        run);
}
// A project with this file starts its own workers. See scripts/setup-oracle.sh.
fs::path launcher(const string &project) { return home / "launch" / project; }
void launch(const string &project) {
  if (!fs::is_regular_file(launcher(project)))
    return;
  // The job is already saved, so a failed start must not look like a failed request.
  try {
    require(!exec({launcher(project).string()}).code, "launcher failed");
  } catch (const std::exception &e) {
    std::cerr << "hq: queued, but no worker started yet: " << e.what() << '\n';
  }
}
Rows handle(DB &db, Row &p, const string &worker) {
  auto op = p.at("op");
  auto q = [&](const string &sql) { return db.query(sql, p); };
  bool mail = p.contains("token") && p["token"].starts_with("m-");
  bool supervision = op == "beat" || op == "finish";
  if (worker == "#mail")
    require(mail, "mailbox access denied");
  else if (!worker.empty())
    require((op == "claim" || supervision) && p["worker"] == worker, "worker access denied");
  if (p.contains("token")) {
    if (mail)
      require(op == "memo" || op == "reply" || op == "thread" || op == "block" || op == "list" ||
                  op == "inbox" || op == "show",
              "mailbox access denied");
    else
      require(supervision, "run access denied");
  } else
    require(!supervision && op != "reply", "missing token");
  if (mail || supervision) {
    auto match = q("SELECT t.id,r.id AS run,r.worker,t.private FROM runs r JOIN tasks t ON "
                   "t.current=r.id WHERE t.project=:project AND r." +
                   string(mail ? "mail" : "token") +
                   "=:token AND r.status='running' AND r.expires>CAST(strftime('%s','now') AS INTEGER)");
    require(!match.empty() && (mail || p["worker"] == match[0]["worker"]),
            "invalid or expired run");
    auto id = match[0]["id"];
    if (mail) {
      require(p["all"] != "1", "access denied");
      bool shared = match[0]["private"] == "0";
      if (op == "list" || op == "inbox")
        require(shared, "access denied");
      if (!p["id"].empty() && p["id"] != id)
        require(shared && (op == "show" || op == "reply"), "access denied");
    }
    if (p["id"].empty() || supervision)
      p["id"] = id;
    p["run"] = match[0]["run"];
  }
  if (p["skip"].empty())
    p["skip"] = "0";
  number(p["skip"], 0);
  const string page = " LIMIT 12 OFFSET :skip";
  auto project = name(p.at("project"));
  if (op == "init") {
    q("INSERT OR IGNORE INTO projects VALUES(:project)");
    return {{{"project", project}}};
  }
  require(!q("SELECT 1 FROM projects WHERE name=:project").empty(), "unknown project, run hq init");
  if (op == "assign") {
    if (p["private"].empty())
      p["private"] = "0";
    number(p["private"], 0, 1);
    // A job for one machine carries the tag "@machine". Only its workers offer that tag.
    auto &machine = p["machine"];
    bool own = fs::is_regular_file(launcher(project)) && (machine.empty() || machine == "oracle");
    if (own)
      machine = "oracle";
    if (!machine.empty() && p["agent"] == "default")
      p["agent"] = "claude";
    name(p.at("agent"));
    tags(p.at("tags"));
    if (own) {
      require(p["agent"] == "claude" || p["agent"] == "codex",
              "Oracle runs claude or codex, name a machine for other agents");
      require(p["tags"].empty(), "Oracle has no tags, name a machine to use --requires");
    } else if (!machine.empty()) {
      name(machine);
      require(!q("SELECT 1 FROM workers WHERE project=:project AND "
                 "(name=:machine OR name=:machine||'-'||:agent) AND "
                 "instr(','||agent||',',','||:agent||',')>0")
                   .empty(),
              "no " + p["agent"] + " worker on " + machine + " has ever joined, see hq workers");
    }
    if (!machine.empty())
      p["tags"] += (p["tags"].empty() ? "@" : ",@") + machine;
    commit(p.at("base"));
    require(p.at("prompt").find_first_not_of(" \t\r\n") != string::npos, "empty assignment");
    return q("INSERT INTO tasks(private,project,prompt,agent,tags,base) "
             "VALUES(:private,:project,:prompt,:agent,:tags,:base) RETURNING id,status");
  }
  if (op == "workers")
    return q("SELECT *,CAST(strftime('%s','now') AS INTEGER)-seen AS age, CASE WHEN seen>CAST(strftime('%s','now') AS INTEGER)-60 THEN 'online' ELSE "
             "'stale' END AS liveness FROM workers WHERE project=:project ORDER BY name" +
             page);
  if (op == "list" || op == "inbox") {
    string filter = op == "inbox" && p["all"] == "1" ? "1" : "t.project=:project";
    if (op == "inbox")
      filter += " AND t.memo!=''";
    if (mail)
      filter += " AND t.private=0";
    string order = op == "inbox"
                       ? " ORDER BY (t.status='blocked') DESC,(t.status='review') DESC,t.id DESC"
                       : " ORDER BY t.id DESC";
    return q(view + "WHERE " + filter + order + page);
  }
  if (op == "claim") {
    name(p.at("worker"));
    require(!p.at("agent").empty(), "missing agent");
    tags(p.at("agent"));
    tags(p.at("tags"));
    number(p.at("slots"), 1, 128);
    if (!p["host"].empty())
      name(p.at("host"));
    number(p.at("interactive"), 0, 1);
    auto active =
        q("SELECT count(*) AS n FROM runs WHERE worker=:worker AND status='running'")[0]["n"];
    if (active != "0") {
      require(!q("SELECT 1 FROM workers WHERE name=:worker AND project=:project AND slots=:slots "
                 "AND agent=:agent AND tags=:tags AND interactive=:interactive AND host=:host")
                   .empty(),
              "worker name already active");
      if (number(active) >= number(p["slots"]))
        return {};
    }
    q("INSERT OR REPLACE INTO workers "
      "VALUES(:worker,:project,:agent,:tags,:slots,:host,:interactive,CAST(strftime('%s','now') AS INTEGER))");
    // laptop-claude answers to both "laptop-claude" and "laptop".
    p["offers"] = p["tags"] + ",@" + p["worker"];
    if (p["worker"].ends_with("-" + p["agent"]))
      p["offers"] += ",@" + p["worker"].substr(0, p["worker"].size() - p["agent"].size() - 1);
    auto jobs = q(R"SQL(SELECT id,prompt,base,agent FROM tasks
 WHERE project=:project AND status='queued' AND instr(','||:agent||',',','||agent||',')>0
 AND NOT EXISTS(SELECT 1 FROM json_each('["'||replace(tags,',','","')||'"]')
 WHERE value!='' AND instr(','||:offers||',',','||value||',')=0)
 ORDER BY id LIMIT 1)SQL");
    if (jobs.empty())
      return {};
    auto &j = jobs.front();
    p["id"] = j["id"];
    j["token"] = p["token"] = nonce();
    j["mail"] = p["mail"] = "m-" + nonce();
    j["run"] = p["run"] = q(
        "INSERT INTO runs(task,worker,host,interactive,mail,token,status,expires) "
        "VALUES(:id,:worker,:host,:interactive,:mail,:token,'running',CAST(strftime('%s','now') AS INTEGER)+60) RETURNING id")
        [0]["id"];
    string label = "hq-" + p["id"] + "-" + p["run"] + "-" + nonce().substr(0, 20);
    j["session"] = p["session"] = label;
    j["branch"] = p["branch"] = "hq/" + label;
    q("UPDATE runs SET branch=:branch,session=:session WHERE id=:run");
    q("UPDATE tasks SET status='running',current=:run WHERE id=:id");
    return jobs;
  }
  if (supervision) {
    q("UPDATE workers SET seen=CAST(strftime('%s','now') AS INTEGER) WHERE name=(SELECT worker FROM runs WHERE id=:run)");
    if (!p["chunk"].empty()) {
      auto &chunk = p["chunk"];
      require(chunk.size() % 2 == 0 && chunk.find_first_not_of("0123456789abcdef") == string::npos,
              "invalid log hex");
      // SQLite offsets are 64-bit. Compare canonical decimal strings without narrowing.
      auto last = q("SELECT offset+length(CAST(chunk AS BLOB))/2 AS next FROM logs "
                    "WHERE run=:run ORDER BY offset DESC LIMIT 1");
      const auto &offset = p.at("offset");
      require(offset == (last.empty() ? "0" : last.front().at("next")) ||
                  !q("SELECT 1 FROM logs WHERE run=:run AND offset=:offset AND CAST(offset AS "
                     "TEXT)=:offset AND chunk=:chunk")
                       .empty(),
              "invalid log offset");
      q("INSERT OR IGNORE INTO logs(run,chunk,offset) VALUES(:run,:chunk,:offset)");
    }
    if (op == "beat") {
      if (!p["base"].empty()) {
        commit(p["base"]);
        q("UPDATE tasks SET base=:base WHERE id=:id");
      }
      q("UPDATE runs SET expires=CAST(strftime('%s','now') AS INTEGER)+60 WHERE id=:run");
      return q("SELECT status FROM tasks WHERE id=:id");
    }
    auto s = p.at("status");
    require(s == "failed" || s == "completed" || s == "review" || s == "blocked" || s == "stopped",
            "invalid outcome");
    q(R"SQL(UPDATE tasks SET status=CASE WHEN status='stopping' THEN 'stopped' WHEN status='blocked' THEN 'blocked' ELSE :status END,
 memo=CASE WHEN explicit=0 THEN :detail ELSE memo END WHERE id=:id)SQL");
    return q("UPDATE runs SET status=(SELECT status FROM tasks WHERE "
             "id=:id),detail=:detail,finished=CAST(strftime('%s','now') AS INTEGER) WHERE id=:run RETURNING status");
  }
  number(p.at("id"));
  auto task = q(view + "WHERE t.project=:project AND t.id=:id" +
                (mail ? string(" AND (t.private=0 OR t.current=:run)") : ""));
  require(!task.empty(), "assignment not found");
  auto status = task.front()["status"];
  if (op == "show")
    return task;
  if (op == "thread")
    return q("SELECT * FROM messages WHERE task=:id ORDER BY id" + page);
  if (op == "runs")
    return q("SELECT id,worker,branch,session,status,started,finished,detail FROM runs WHERE "
             "task=:id ORDER BY id" +
             page);
  if (op == "logs") {
    number(p.at("after"), 0);
    if (p["run"].empty())
      p["run"] = task[0]["run"];
    require(!q("SELECT 1 FROM runs WHERE task=:id AND id=:run").empty(), "run not found");
    return q("SELECT id,run,chunk FROM logs WHERE run=:run AND id>:after ORDER BY id LIMIT 32");
  }
  if (op == "block" || op == "resume" || op == "resolve" || op == "send" || op == "memo" ||
      op == "reply") {
    require(p.at("body").find_first_not_of(" \t\r\n") != string::npos, "empty message");
    p["sender"] = p["token"].empty() ? "human" : "run-" + p["run"];
    if (op == "resolve") {
      require(status == "review", "not in review");
      q("UPDATE tasks SET status='completed',memo=:body,explicit=1 WHERE id=:id");
    }
    if (op == "block") {
      require(status == "running", "not running");
      q("UPDATE tasks SET status='blocked' WHERE id=:id");
    }
    if (op == "resume") {
      require(status == "blocked", "assignment is not blocked");
      require(task.front()["run_status"] == "running", "run ended, send guidance and retry");
      q("UPDATE tasks SET status='running',memo='',explicit=0 WHERE id=:id");
      p["sender"] = "human/resume";
    }
    if (op == "memo")
      require(status != "blocked", "resume or stop before replacing an open question");
    if (op == "memo" || op == "block")
      q("UPDATE tasks SET explicit=1,memo=:body WHERE id=:id");
    return q("INSERT INTO messages(task,sender,body) VALUES(:id,:sender,:body) RETURNING id");
  }
  bool live = !q("SELECT 1 FROM runs WHERE task=:id AND status='running'").empty();
  if (op == "stop") {
    require(status == "queued" || live, "assignment is not active");
    return q("UPDATE tasks SET memo=CASE status WHEN 'blocked' THEN '' ELSE memo END,"
             "explicit=CASE status WHEN 'blocked' THEN 0 ELSE explicit END,"
             "status=CASE status WHEN 'queued' THEN 'stopped' ELSE 'stopping' END "
             "WHERE id=:id RETURNING id,status");
  }
  if (op == "retry") {
    require(!live && status != "queued" && status != "running" && status != "stopping",
            "already active");
    // Authored memos and questions remain in messages. A fresh run owns its own preview.
    return q("UPDATE tasks SET status='queued',current=NULL,memo='',explicit=0 "
             "WHERE id=:id RETURNING id,status");
  }
  fail("unknown operation");
}
} // namespace

string hex(const string &s) {
  const char *digits = "0123456789abcdef";
  string out;
  out.reserve(2 * s.size());
  for (unsigned char c : s) {
    out += digits[c / 16];
    out += digits[c % 16];
  }
  return out;
}
string decode(const string &s) {
  require(s.size() % 2 == 0, "invalid hex");
  string out;
  out.reserve(s.size() / 2);
  auto nibble = [](char c) {
    if (c >= '0' && c <= '9')
      return c - '0';
    if (c < 'a' || c > 'f')
      fail("invalid hex");
    return c - 'a' + 10;
  };
  for (size_t i = 0; i < s.size(); i += 2)
    out += char(16 * nibble(s[i]) + nibble(s[i + 1]));
  return out;
}
string nonce() { return codec().query("SELECT lower(hex(randomblob(24))) AS value")[0]["value"]; }
string json(const Row &row) {
  string out = "{";
  for (auto &[k, v] : row) {
    if (out.size() > 1)
      out += ',';
    out += quote(k) + ":" + quote(v);
  }
  return out + "}";
}
string json(const Rows &rows) {
  string out = "[";
  for (auto &row : rows) {
    if (out.size() > 1)
      out += ',';
    out += json(row);
  }
  return out + "]";
}
Row parse(const string &s) {
  require(s.starts_with("{") && s.find('\0') == string::npos, "expected JSON object");
  for (size_t i = 0; i < s.size(); ++i)
    if (s[i] == '\\')
      require(s.compare(++i, 5, "u0000") != 0, "NUL field");
  Row row;
  for (auto &pair :
       codec().query("SELECT key,value,type FROM json_each(:s) LIMIT 33", {{"s", s}})) {
    require(pair["type"] == "text" && pair["value"].find('\0') == string::npos,
            "expected string fields");
    require(row.size() < 32 && row.emplace(pair["key"], pair["value"]).second, "invalid fields");
  }
  return row;
}
Rows parse_rows(const string &s) {
  require(s.starts_with("["), "bad response");
  Rows rows;
  for (auto &item : codec().query("SELECT type,value FROM json_each(:s) LIMIT 33", {{"s", s}})) {
    require(item.at("type") == "object" && rows.size() < 32, "invalid response row");
    rows.push_back(parse(item.at("value")));
  }
  return rows;
}
Rows dispatch(Row req, const string &restricted_worker) {
  require(req.at("v") == "1", "unsupported protocol");
  for (auto &[key, value] : req)
    require(value.size() <= (key == "chunk" ? 2 * log_batch : 65536), "field too large");
  require(req["tags"].size() <= 1024, "too many tags");
  auto &db = database();
  const auto &op = req.at("op");
  bool read = op == "list" || op == "inbox" || op == "thread" || op == "show" || op == "logs" ||
              op == "runs" || op == "workers";
  bool committed = false;
  db.script(read ? "BEGIN" : "BEGIN IMMEDIATE");
  try {
    // Readers normally use a WAL snapshot without taking the single writer lock.
    // Reopen as a writer instead of upgrading a potentially stale snapshot.
    if (read &&
        !db.query("SELECT 1 FROM runs WHERE status='running' AND expires<=CAST(strftime('%s','now') AS INTEGER) LIMIT 1")
             .empty()) {
      db.script("ROLLBACK");
      db.script("BEGIN IMMEDIATE");
      read = false;
    }
    if (!read)
      expire(db);
    auto result = handle(db, req, restricted_worker);
    db.script("COMMIT");
    committed = true;
    if (op == "assign" || op == "retry")
      launch(req.at("project"));
    return result;
  } catch (...) {
    if (!committed)
      db.script("ROLLBACK");
    throw;
  }
}
void serve(const string &worker, const string &project) {
  std::vector<char> line(1024 * 1024);
  while (std::cin.getline(line.data(), line.size())) {
    try {
      auto req = parse(string(line.data(), std::cin.gcount() - (std::cin.eof() ? 0 : 1)));
      require(project.empty() || req.at("project") == project, "project access denied");
      auto rows = dispatch(req, worker);
      std::cout << json(rows) << std::endl;
    } catch (const std::exception &e) {
      std::cout << json(Row{{"error", e.what()}}) << std::endl;
    }
  }
}
Rows Client::ask(string op, Row p) const {
  p["v"] = "1";
  p["op"] = op;
  p["project"] = project;
  if (!token.empty()) {
    p["token"] = token;
    p["worker"] = worker;
  }
  if (host.empty())
    return dispatch(std::move(p));
  return exchange_ssh(host, op, json(p) + "\n");
}
} // namespace hq
