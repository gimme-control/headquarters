#include "orc.hpp"
#include <sqlite3.h>

namespace orc {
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
  void enable_wal() {
    // SQLite can return BUSY immediately during the journal-mode transition.
    const auto until = std::chrono::steady_clock::now() + 10s;
    sqlite3_busy_timeout(db, 200);
    for (;;) {
      try {
        require(query("PRAGMA journal_mode=WAL").front().at("journal_mode") == "wal",
                "WAL unavailable");
        break;
      } catch (const std::runtime_error &) {
        if (sqlite3_errcode(db) != SQLITE_BUSY || std::chrono::steady_clock::now() >= until)
          throw;
        std::this_thread::sleep_for(20ms);
      }
    }
    sqlite3_busy_timeout(db, 10000);
  }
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
      bool blob = std::string_view(sqlite3_bind_parameter_name(stmt, i)) == ":binary";
      auto rc = blob ? sqlite3_bind_blob(stmt, i, value.data(), int(value.size()), SQLITE_STATIC)
                     : sqlite3_bind_text(stmt, i, value.data(), int(value.size()), SQLITE_STATIC);
      if (rc != SQLITE_OK)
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
CREATE TABLE IF NOT EXISTS projects(name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS workers(
 name TEXT, project TEXT, agent TEXT, tags TEXT, slots INTEGER, host TEXT,
 interactive INTEGER, seen INTEGER, PRIMARY KEY(project,name));
CREATE TABLE IF NOT EXISTS tasks(
 id INTEGER PRIMARY KEY,project TEXT NOT NULL REFERENCES projects(name),
 private INTEGER,prompt TEXT NOT NULL,agent TEXT NOT NULL,tags TEXT NOT NULL,base TEXT NOT NULL,
 status TEXT DEFAULT 'queued',memo TEXT DEFAULT '',explicit INTEGER DEFAULT 0,current INTEGER,created INTEGER DEFAULT(CAST(strftime('%s','now') AS INTEGER)),
 policy TEXT NOT NULL DEFAULT 'auto', submitted TEXT);
CREATE INDEX IF NOT EXISTS queue ON tasks(project,agent,status,id);
CREATE TABLE IF NOT EXISTS runs(
 id INTEGER PRIMARY KEY,task INTEGER REFERENCES tasks(id),worker TEXT,host TEXT,
 interactive INTEGER,branch TEXT,session TEXT,mail TEXT UNIQUE,token TEXT UNIQUE,status TEXT,
 started INTEGER DEFAULT(CAST(strftime('%s','now') AS INTEGER)),expires INTEGER,finished INTEGER,detail TEXT DEFAULT '', actual_base TEXT);
CREATE INDEX IF NOT EXISTS lease ON runs(status,expires);
CREATE INDEX IF NOT EXISTS capacity ON runs(worker,status);
CREATE INDEX IF NOT EXISTS attempts ON runs(task,id);
CREATE TABLE IF NOT EXISTS messages(
 id INTEGER PRIMARY KEY,task INTEGER REFERENCES tasks(id),sender TEXT,body TEXT,created INTEGER DEFAULT(CAST(strftime('%s','now') AS INTEGER)));
CREATE INDEX IF NOT EXISTS thread ON messages(task,id);
CREATE TABLE IF NOT EXISTS logs(
 id INTEGER PRIMARY KEY,run INTEGER REFERENCES runs(id),chunk TEXT,offset INTEGER,UNIQUE(run,offset));
CREATE INDEX IF NOT EXISTS log_page ON logs(run,id);

)SQL";

// v3 keeps historical hexadecimal log rows intact and stores new output as BLOBs.
void migrate(DB &db) {
  db.script("BEGIN IMMEDIATE");
  auto v = db.query("PRAGMA user_version").front().at("user_version");
  if (v == "0") {
    require(db.query("SELECT 1 FROM sqlite_schema WHERE type='table' LIMIT 1").empty(),
            "refusing to initialize nonempty unversioned database");
    db.script(schema);
  } else if (v == "2") {
    require(db.query("SELECT 1 FROM pragma_table_info('tasks') WHERE name IN ('policy','submitted')").empty(),
            "mixed schema detected: use maintenance.py repair-copy on a verified backup");
    require(db.query("SELECT 1 FROM runs WHERE status='running' AND expires>CAST(strftime('%s','now') AS INTEGER) LIMIT 1").empty(),
            "drain active v2 workers before schema upgrade");
    db.script(R"SQL(
      ALTER TABLE tasks ADD COLUMN policy TEXT NOT NULL DEFAULT 'auto';
      ALTER TABLE tasks ADD COLUMN submitted TEXT;
      UPDATE tasks SET submitted=base;
      ALTER TABLE runs ADD COLUMN actual_base TEXT;
    )SQL");
  }
  if (v == "0" || v == "2")
    db.script(R"SQL(
      CREATE TABLE events(id INTEGER PRIMARY KEY, task INTEGER REFERENCES tasks(id),
        run INTEGER, kind TEXT NOT NULL, created INTEGER DEFAULT (strftime('%s','now')));
      CREATE INDEX event_page ON events(task,id);
      CREATE TABLE requests(project TEXT, request_id TEXT, task INTEGER REFERENCES tasks(id),
        original_base TEXT, PRIMARY KEY(project,request_id));
      CREATE TRIGGER created_task AFTER INSERT ON tasks BEGIN
        INSERT INTO events(task,kind) VALUES(NEW.id,NEW.status);
      END;
      CREATE TRIGGER changed_task AFTER UPDATE OF status ON tasks
      WHEN OLD.status != NEW.status BEGIN
        INSERT INTO events(task,run,kind) VALUES(NEW.id,NEW.current,NEW.status);
      END;
      CREATE TRIGGER changed_base AFTER UPDATE OF base ON tasks BEGIN
        INSERT INTO events(task,run,kind) VALUES(NEW.id,NEW.current,'base '||NEW.base);
      END;
      PRAGMA user_version=3;
    )SQL");
  else
    require(v == "3", "unsupported database version " + v);
  // Older v3 programs ignore this column, so going back to one stays safe.
  if (db.query("SELECT 1 FROM pragma_table_info('tasks') WHERE name='model'").empty())
    db.script("ALTER TABLE tasks ADD COLUMN model TEXT NOT NULL DEFAULT ''");
  // Projects that share a database can each have a laptop-claude.
  if (db.query("SELECT 1 FROM pragma_table_info('workers') WHERE name='project' AND pk").empty()) {
    db.script("ALTER TABLE workers RENAME TO old_workers");
    db.script(schema);
    db.script("INSERT INTO workers SELECT * FROM old_workers; DROP TABLE old_workers");
  }
  db.script(R"SQL(
    CREATE INDEX IF NOT EXISTS task_history ON tasks(project,id);
    CREATE INDEX IF NOT EXISTS queued_tasks ON tasks(project,id) WHERE status='queued';
    CREATE INDEX IF NOT EXISTS inbox_order ON tasks(project,(status='blocked') DESC,
      (status='review') DESC,id DESC) WHERE memo!='';
    CREATE INDEX IF NOT EXISTS recent_failures ON runs(worker,finished) WHERE status='failed';
    COMMIT;
  )SQL");
}

DB &database() {
  thread_local auto db = [] {
    fs::create_directories(home);
    auto d = std::make_unique<DB>((home / "orc.sqlite3").string());
    d->enable_wal();
    d->script("PRAGMA foreign_keys=ON;");
    // Only skip the writer lock for an already current installation. All
    // migration decisions are made after BEGIN IMMEDIATE in migrate().
    if (d->query("SELECT 1 FROM pragma_user_version WHERE user_version=3 AND "
                 "(SELECT count(*) FROM sqlite_schema WHERE type='index' AND name IN "
                 "('task_history','queued_tasks','inbox_order','recent_failures'))=4 AND "
                 "EXISTS(SELECT 1 FROM pragma_table_info('tasks') WHERE name='model') AND "
                 "EXISTS(SELECT 1 FROM pragma_table_info('workers') WHERE name='project' AND pk)").empty())
      migrate(*d);
    return d;
  }();
  return *db;
}
} // namespace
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
namespace {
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
// Passed on to the agent's own --model, so it must not look like another option.
// Whether the model exists is for the agent to say.
void model(const string &s) {
  require(s.empty() || (s.size() <= 128 && std::isalnum(static_cast<unsigned char>(s.front())) &&
                        s.find_first_not_of("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
                                            "._:/@[]-") == string::npos),
          "invalid model: " + s);
}
const string view =
    R"SQL(SELECT t.id,t.project,t.prompt,t.status,t.memo,t.agent,t.tags,t.base,t.created,t.policy,t.submitted,t.model,
 r.id AS run,r.worker,r.branch,r.host,r.session,r.interactive,r.detail,r.status AS run_status
 FROM tasks t LEFT JOIN runs r ON r.id=t.current )SQL";
const string silent = "No contact with the worker. The job may still be running there and "
                      "reports back by itself. A retry replaces it.";
void expire(DB &db) {
  // Use the exact set of expired attempts even if the second changes mid-transaction.
  auto lost = db.query(
      "UPDATE runs SET status='lost',detail='" + silent + "',"
      "finished=CAST(strftime('%s','now') AS INTEGER) WHERE status='running' AND expires<=CAST(strftime('%s','now') AS INTEGER) RETURNING task,id");
  // The task already holds the exact open question. Never reconstruct it
  // from message timestamps, which only have one-second precision.
  for (const auto &run : lost)
    db.query(
        "UPDATE tasks SET status='lost',memo=CASE WHEN memo='' "
        "THEN '" + silent + "' ELSE memo END WHERE id=:task AND current=:id",
        run);
}
// The worker of a lost attempt is back, and nothing has replaced the attempt.
// Continue where it was, including a question or a stop nobody could deliver.
void revive(DB &db, Row &p) {
  auto q = [&](const string &sql) { return db.query(sql, p); };
  auto before = q("SELECT kind,created FROM events WHERE task=:id AND run=:run "
                  "AND kind IN ('running','blocked','stopping') ORDER BY id DESC LIMIT 1");
  p["before"] = before.empty() ? "running" : before.front().at("kind");
  p["since"] = before.empty() ? "0" : before.front().at("created");
  p["silent"] = silent;
  q("UPDATE runs SET status='running',detail='',finished=NULL,"
    "expires=CAST(strftime('%s','now') AS INTEGER)+60 WHERE id=:run");
  q("UPDATE tasks SET memo=CASE WHEN memo!=:silent THEN memo WHEN :before='blocked' THEN "
    "coalesce((SELECT body FROM messages WHERE task=:id AND created>=CAST(:since AS INTEGER) "
    "ORDER BY id LIMIT 1),'') ELSE '' END, "
    "status=CASE status WHEN 'lost' THEN :before ELSE 'stopping' END WHERE id=:id");
}
// A project with this file starts its own workers. See scripts/project.sh.
fs::path launcher(const string &project) { return home / "launch" / project; }
bool launch(const string &project) {
  // The job is already saved, so a failed start must not look like a failed request.
  try {
    if (fs::is_regular_file(launcher(project)))
      require(!exec({launcher(project).string()}).code, "launcher failed");
    return true;
  } catch (const std::exception &e) {
    std::cerr << "orc: queued, but no worker started yet: " << e.what() << '\n';
    return false;
  }
}
// Back off just the failing provider on this worker. A second provider on
// the same machine can still make progress. Never replay the failed task.
string cooling(DB &db, const string &project, const string &worker) {
  auto rows = db.query(R"SQL(
    SELECT DISTINCT t.agent FROM runs r JOIN tasks t ON t.id=r.task
    WHERE r.worker=:worker AND r.status='failed' AND t.project=:project
    AND r.finished>CAST(strftime('%s','now') AS INTEGER)-300 AND (
       r.detail LIKE 'exit %: provider authentication failed,%'
       OR (r.detail LIKE 'exit %: provider rate limit,%'
           AND r.finished>CAST(strftime('%s','now') AS INTEGER)-60))
    ORDER BY t.agent)SQL", {{"worker", worker}, {"project", project}});
  string agents;
  for (const auto &r : rows)
    agents += (agents.empty() ? "" : ",") + r.at("agent");
  return agents;
}

const string fresh_worker =
    "SELECT 1 FROM workers WHERE name=:worker AND project=:project AND slots=:slots "
    "AND agent=:agent AND tags=:tags AND interactive=:interactive AND host=:host "
    "AND seen>CAST(strftime('%s','now') AS INTEGER)-10";
const string queued_work =
    "SELECT 1 FROM tasks INDEXED BY queued_tasks WHERE project=:project AND status='queued' LIMIT 1";

Rows claim(DB &db, Row &p, bool idle) {
  auto q = [&](const string &sql) { return db.query(sql, p); };
  name(p.at("worker"));
  require(!p.at("agent").empty(), "missing agent");
  require(p["tags"].find('@') == string::npos, "machine tags are reserved");
  tags(p.at("agent"));
  tags(p.at("tags"));
  number(p.at("slots"), 1, 128);
  if (!p["host"].empty())
    name(p.at("host"));
  number(p.at("interactive"), 0, 1);
  if (idle)
    return {};
  p.try_emplace("chats", "0");
  p.try_emplace("jobs", "1");
  // A chat mostly waits for a person, so it does not use up a slot.
  auto active = q("SELECT count(*) AS runs,count(*) FILTER(WHERE policy!='chat') AS jobs "
                  "FROM runs JOIN tasks ON tasks.id=runs.task "
                  "WHERE worker=:worker AND project=:project AND runs.status='running'").front();
  require(active["runs"] == "0" ||
              !q("SELECT 1 FROM workers WHERE name=:worker AND project=:project AND slots=:slots "
                 "AND agent=:agent AND tags=:tags AND interactive=:interactive AND host=:host").empty(),
          "worker name already active");
  if (number(active["jobs"], 0) >= number(p["slots"]))
    p["jobs"] = "0";
  if (p["jobs"] == "0" && p["chats"] == "0")
    return {};
  // A fresh, unchanged registration needs no rewrite on every slot probe.
  if (q(fresh_worker).empty())
    q("INSERT OR REPLACE INTO workers "
    "VALUES(:worker,:project,:agent,:tags,:slots,:host,:interactive,CAST(strftime('%s','now') AS INTEGER))");
  // laptop-claude answers to both "laptop-claude" and "laptop".
  p["offers"] = p["tags"] + ",@" + p["worker"];
  if (q(queued_work).empty())
    return {};
  p["cooling"] = cooling(db, p.at("project"), p.at("worker"));
  p.try_emplace("gpu_busy", "0");
  auto jobs = q(R"SQL(SELECT id,prompt,base,agent,tags,policy,model FROM tasks INDEXED BY queued_tasks
 WHERE project=:project AND status='queued' AND instr(','||:agent||',',','||agent||',')>0
 AND CASE policy WHEN 'chat' THEN :chats ELSE :jobs END='1'
 AND instr(','||:cooling||',',','||agent||',')=0
 AND (:gpu_busy!='1' OR (instr(','||tags||',',',gpu,')=0 AND instr(','||tags||',',',cuda,')=0))
 AND NOT EXISTS(SELECT 1 FROM json_each('["'||replace(tags,',','","')||'"]')
 WHERE value!='' AND instr(','||:offers||',',','||value||',')=0
 AND NOT (substr(value,1,1)='@' AND :worker=substr(value,2)||'-'||tasks.agent))
 ORDER BY id LIMIT 1)SQL");
  if (jobs.empty())
    return {};
  auto &j = jobs.front();
  if (j["policy"] == "chat")
    p["interactive"] = "1";
  p["id"] = j["id"];
  p["base"] = j["base"];
  j["token"] = p["token"] = nonce();
  j["mail"] = p["mail"] = "m-" + nonce();
  j["run"] = p["run"] = q(
      "INSERT INTO runs(task,worker,host,interactive,mail,token,status,expires) "
      "VALUES(:id,:worker,:host,:interactive,:mail,:token,'running',CAST(strftime('%s','now') AS INTEGER)+60) RETURNING id")
      [0]["id"];
  string label = "orc-" + p["id"] + "-" + p["run"] + "-" + nonce().substr(0, 20);
  j["session"] = p["session"] = label;
  j["branch"] = p["branch"] = "orc/" + label;
  q("UPDATE runs SET branch=:branch,session=:session,actual_base=:base WHERE id=:run");
  q("UPDATE tasks SET status='running',current=:run WHERE id=:id");
  return jobs;
}

Rows supervise(DB &db, Row &p, const string &op, const string &run_status) {
  auto q = [&](const string &sql) { return db.query(sql, p); };
  // The reply to an accepted result got lost. Repeat the reply, change nothing.
  if (run_status != "running" && run_status != "lost")
    return {{{"status", run_status}}};
  if (run_status == "lost")
    revive(db, p);
  q("UPDATE workers SET seen=CAST(strftime('%s','now') AS INTEGER) "
    "WHERE project=:project AND name=(SELECT worker FROM runs WHERE id=:run) "
    "AND seen<=CAST(strftime('%s','now') AS INTEGER)-10");
  if (!p["chunk"].empty()) {
    auto &chunk = p["chunk"];
    require(chunk.size() % 2 == 0 && chunk.find_first_not_of("0123456789abcdef") == string::npos,
            "invalid log hex");
    // SQLite offsets are 64-bit. Compare canonical decimal strings without narrowing.
    auto last = q("SELECT offset+length(CAST(chunk AS BLOB))/(CASE typeof(chunk) WHEN 'blob' THEN 1 ELSE 2 END) AS next FROM logs "
                  "WHERE run=:run ORDER BY offset DESC LIMIT 1");
    p["binary"] = decode(chunk);
    const auto &offset = p.at("offset");
    require(offset == (last.empty() ? "0" : last.front().at("next")) ||
                !q("SELECT 1 FROM logs WHERE run=:run AND offset=:offset AND CAST(offset AS "
                   "TEXT)=:offset AND (chunk=:chunk OR chunk=:binary)")
                     .empty(),
            "invalid log offset");
    q("INSERT OR IGNORE INTO logs(run,chunk,offset) VALUES(:run,:binary,:offset)");
  }
  if (op == "beat") {
    q("UPDATE runs SET expires=CAST(strftime('%s','now') AS INTEGER)+60 WHERE id=:run");
    return q("SELECT status FROM tasks WHERE id=:id");
  }
  auto s = p.at("status");
  require(s == "failed" || s == "completed" || s == "review" || s == "blocked" || s == "stopped",
          "invalid outcome");
  q(R"SQL(UPDATE tasks SET status=CASE WHEN status='stopping' THEN 'stopped'
 WHEN status='blocked' AND :status NOT IN ('failed','stopped') THEN 'blocked' ELSE :status END,
 memo=CASE WHEN explicit=0 OR (status='blocked' AND :status IN ('failed','stopped'))
 THEN :detail ELSE memo END WHERE id=:id)SQL");
  return q("UPDATE runs SET status=(SELECT status FROM tasks WHERE "
           "id=:id),detail=:detail,finished=CAST(strftime('%s','now') AS INTEGER) WHERE id=:run RETURNING status");
}

Rows assign(DB &db, Row &p, const string &project) {
  auto q = [&](const string &sql) { return db.query(sql, p); };
  if (p["private"].empty())
    p["private"] = "0";
  number(p["private"], 0, 1);
  // A job for one machine carries the tag "@machine". Only its workers offer that tag.
  auto &machine = p["machine"];
  bool own = fs::is_regular_file(launcher(project)) && (machine.empty() || machine == "oracle");
  if (own)
    machine = "oracle";
  const bool chat = p.at("op") == "chat";
  p["policy"] = chat ? "chat" : "submitted";
  if (chat) {
    p["private"] = "1";
    p["prompt"] = "Chat" + (p["model"].empty() ? string{} : " with " + p["model"]);
  }
  if (p["agent"] == "default") {
    // Installed workers offer their agent's name. Only custom ones offer "default".
    const auto agents = q("SELECT group_concat(agent) AS agents FROM workers WHERE project=:project")[0]["agents"];
    const auto here = [&](const string &agent) { return ("," + agents + ",").find("," + agent + ",") != string::npos; };
    if (!machine.empty() || (here("claude") && !here("default")))
      p["agent"] = "claude";
    else if (!agents.empty() && !here("default"))
      p["agent"] = agents.substr(0, agents.find(','));
  }
  name(p.at("agent"));
  tags(p.at("tags"));
  model(p["model"]);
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
            "no " + p["agent"] + " worker on " + machine + " has ever joined, see orc workers");
  }
  if (!machine.empty())
    p["tags"] += (p["tags"].empty() ? "@" : ",@") + machine;
  commit(p.at("base"));
  require(p.at("prompt").find_first_not_of(" \t\r\n") != string::npos, "empty assignment");
  if (!p["request_id"].empty()) {
    name(p["request_id"]);
    auto old = q(R"SQL(SELECT t.id,t.status,
      t.policy=:policy AND t.prompt=:prompt AND t.agent=:agent AND t.tags=:tags AND t.private=:private AND t.model=:model
        AND r.original_base=:base AS same
      FROM requests r JOIN tasks t ON t.id=r.task
      WHERE r.project=:project AND r.request_id=:request_id)SQL");
    if (!old.empty()) {
      require(old.front().at("same") == "1", "request ID already used with different arguments");
      old.front().erase("same");
      old.front()["replayed"] = "1";
      return old;
    }
  }
  auto created = q("INSERT INTO tasks(private,project,prompt,agent,tags,base,policy,submitted,model) "
           "VALUES(:private,:project,:prompt,:agent,:tags,:base,:policy,:base,:model) RETURNING id,status");
  if (!p["request_id"].empty()) {
    p["id"] = created.front().at("id");
    q("INSERT INTO requests VALUES(:project,:request_id,:id,:base)");
  }
  return created;
}

Rows handle(DB &db, Row &p, const string &worker, bool read_only) {
  auto op = p.at("op");
  auto q = [&](const string &sql) { return db.query(sql, p); };
  bool mail = p.contains("token") && p["token"].starts_with("m-");
  bool supervision = op == "beat" || op == "finish";
  string run_status;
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
    auto match = q("SELECT t.id,r.id AS run,r.worker,r.status AS run_status,t.private FROM runs r JOIN tasks t ON "
                   "t.current=r.id WHERE t.project=:project AND r." +
                   string(mail ? "mail" : "token") +
                   "=:token AND (" +
                   (op == "finish" ? "1" : op == "beat" ? "r.status='lost' OR " : "") +
                   (op == "finish" ? "" : "r.status='running' AND r.expires>CAST(strftime('%s','now') AS INTEGER)") + ")");
    require(!match.empty() && (mail || p["worker"] == match[0]["worker"]),
            superseded);
    run_status = match[0]["run_status"];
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
  const bool cursor = !p["cursor"].empty();
  if (cursor)
    number(p["cursor"]);
  p.try_emplace("limit", "12");
  number(p.at("limit"), 1, 12);
  const string page = cursor ? " LIMIT :limit" : " LIMIT :limit OFFSET :skip";
  auto project = name(p.at("project"));
  if (op == "init") {
    q("INSERT OR IGNORE INTO projects VALUES(:project)");
    return {{{"project", project}}};
  }
  require(!q("SELECT 1 FROM projects WHERE name=:project").empty(), "unknown project, run orc init");
  if (op == "assign" || op == "chat")
    return assign(db, p, project);
  if (op == "workers") {
    auto workers = q(R"SQL(WITH capacity AS (
      SELECT w.*,CAST(strftime('%s','now') AS INTEGER)-seen AS age,
        (SELECT count(*) FROM runs r JOIN tasks t ON t.id=r.task WHERE r.worker=w.name
          AND r.status='running' AND t.project=w.project AND t.policy!='chat') AS busy
      FROM workers w WHERE project=:project)
      SELECT *,CASE WHEN age<60 THEN 'online' ELSE 'stale' END AS liveness,
        CASE WHEN age<60 THEN max(0,slots-busy) ELSE 0 END AS free,
        CASE WHEN age>=60 THEN 'stale' WHEN busy>=slots THEN 'full' ELSE 'available' END AS state
      FROM capacity ORDER BY name)SQL" + page);
    for (auto &w : workers) {
      if (w.at("name") == "oracle" && w.at("busy") == "0" &&
          fs::is_regular_file(launcher(project)))
        w["state"] = "on-demand";
      auto deferred = cooling(db, project, w.at("name"));
      if (!deferred.empty()) {
        w["deferred_agents"] = deferred;
        // The worker's list is in registration order. The database returns
        // sorted providers and can include a provider no longer offered.
        std::istringstream offered(w.at("agent"));
        const string cooling_now = "," + deferred + ",";
        bool all_deferred = true;
        for (string agent; std::getline(offered, agent, ',');)
          if (cooling_now.find("," + agent + ",") == string::npos) {
            all_deferred = false;
            break;
          }
        if (all_deferred) {
          w["free"] = "0";
          w["state"] = "provider backoff";
        }
      }
    }
    return workers;
  }
  if (op == "status" || op == "doctor" || op == "capabilities") {
    auto info = build_info();
    info["project"] = project;
    info["schema"] = "3";
    info["sqlite"] = sqlite3_libversion();
    info["routing"] = fs::is_regular_file(launcher(project)) ? "oracle (on demand)" : "polling";
    if (op == "doctor") {
      info["integrity"] = db.query("PRAGMA quick_check(1)").front().at("quick_check");
      info["journal"] = db.query("PRAGMA journal_mode").front().at("journal_mode");
      // maintenance.py writes this only after a verified snapshot.
      long long saved = 0;
      std::ifstream(home / "last-backup") >> saved;
      info["last_backup"] = to_string(saved);
      const auto now = std::chrono::duration_cast<std::chrono::seconds>(
          std::chrono::system_clock::now().time_since_epoch()).count();
      info["backup"] = saved <= 0 ? "never" : now - saved > 36 * 3600 ? "STALE" : "ok";
      info["disk_free_bytes"] = to_string(fs::space(home).available);
    }
    for (auto &r : q("SELECT status,count(*) n FROM tasks WHERE project=:project GROUP BY status"))
      info["tasks_" + r.at("status")] = r.at("n");
    return {info};
  }
  if (op == "list" || op == "inbox") {
    string filter = op == "inbox" && p["all"] == "1" ? "1" : "t.project=:project";
    if (op == "inbox")
      filter += " AND t.memo!=''";
    if (mail)
      filter += " AND t.private=0";
    if (cursor) {
      if (op == "inbox")
        filter += " AND ((t.status='blocked'),(t.status='review'),t.id) < "
                  "((:priority='blocked'),(:priority='review'),CAST(:cursor AS INTEGER))";
      else
        filter += " AND t.id<:cursor";
    }
    string order = op == "inbox"
                       ? " ORDER BY (t.status='blocked') DESC,(t.status='review') DESC,t.id DESC"
                       : " ORDER BY t.id DESC";
    return q(view + "WHERE " + filter + order + page);
  }
  if (op == "claim")
    return claim(db, p, read_only);
  if (supervision)
    return supervise(db, p, op, run_status);
  number(p.at("id"));
  auto task = q(view + "WHERE t.project=:project AND t.id=:id" +
                (mail ? string(" AND (t.private=0 OR t.current=:run)") : ""));
  require(!task.empty(), "assignment not found");
  auto status = task.front()["status"];
  if (op == "events")
    return q("SELECT id,run,kind,created FROM events WHERE task=:id ORDER BY id" + page);
  if (op == "show") {
    auto last = q("SELECT kind FROM events WHERE task=:id ORDER BY id DESC LIMIT 1");
    if (!last.empty())
      task.front()["last_event"] = last.front().at("kind");
    return task;
  }
  if (op == "thread") {
    const bool desc = p["newest"] == "1";
    string sql = desc ? "SELECT *,1 AS _newest FROM messages WHERE task=:id"
                      : "SELECT * FROM messages WHERE task=:id";
    if (cursor)
      sql += desc ? " AND id<:cursor" : " AND id>:cursor";
    return q(sql + (desc ? " ORDER BY id DESC" : " ORDER BY id") + page);
  }
  if (op == "runs") {
    // The human show view needs a single attempt, even after many retries.
    const string selected = p["run"].empty() ? "" : " AND id=:run";
    return q("SELECT id,worker,branch,session,status,actual_base,started,finished,detail FROM runs WHERE "
             "task=:id" + selected + " ORDER BY id" + page);
  }
  if (op == "logs") {
    const auto &after = p.at("after");
    long long cursor_id;
    const auto end = after.data() + after.size();
    auto [ptr, ec] = std::from_chars(after.data(), end, cursor_id);
    require(ec == std::errc{} && ptr == end && cursor_id >= 0, "invalid number: " + after);
    if (p["run"].empty())
      p["run"] = task[0]["run"];
    require(!q("SELECT 1 FROM runs WHERE task=:id AND id=:run").empty(), "run not found");
    if (!p["tail"].empty()) {
      int remaining = number(p["tail"], 1, 1048576);
      // Read backwards in small pages. A single response cannot exceed the wire row limit.
      string data;
      p["before"] = "9223372036854775807";
      while (remaining > 0) {
        auto rows = q("SELECT id,typeof(chunk) AS type,chunk FROM logs "
                      "WHERE run=:run AND id<:before ORDER BY id DESC LIMIT 8");
        if (rows.empty())
          break;
        for (auto &r : rows) {
          auto bytes = r["type"] == "blob" ? r["chunk"] : decode(r["chunk"]);
          auto n = std::min<size_t>(remaining, bytes.size());
          data.append(bytes.rbegin(), bytes.rbegin() + n);
          remaining -= int(n);
          if (!remaining)
            break;
        }
        p["before"] = rows.back().at("id");
      }
      std::reverse(data.begin(), data.end());
      return {{{"run", p["run"]}, {"chunk", hex(data)}}};
    }
    return q("SELECT id,run,CASE typeof(chunk) WHEN 'blob' THEN lower(hex(chunk)) ELSE chunk END chunk "
             "FROM logs WHERE run=:run AND id>:after ORDER BY id LIMIT 32");
  }
  // Closing a live chat stops its terminal, and closing a failed or lost job gives up on it.
  // Never turn a stale merge acknowledgement into a stop.
  const bool dead = status == "failed" || status == "lost";
  if (op == "resolve" && p["run"].empty() &&
      (dead || (task.front()["policy"] == "chat" && (status == "queued" || status == "running" || status == "blocked"))))
    op = "stop";
  if (op == "block" || op == "resume" || op == "resolve" || op == "send" || op == "memo" ||
      op == "reply") {
    require(p.at("body").find_first_not_of(" \t\r\n") != string::npos, "empty message");
    if (mail) {
      // Messages can be read by other jobs in the project.
      auto &body = p.at("body");
      const auto &secret = p.at("token");
      for (size_t pos = 0; (pos = body.find(secret, pos)) != string::npos; pos += secret.size())
        body.replace(pos, secret.size(), secret.size(), '*');
    }
    p["sender"] = p["token"].empty() ? "human" : "run-" + p["run"];
    if (op == "resolve") {
      require(status == "review", "not in review");
      require(p["run"].empty() || p["run"] == task.front().at("run"),
              "this job has another attempt, review it separately");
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
    // The worker of a lost job is told if it ever comes back.
    if (dead)
      return q("UPDATE tasks SET status='stopped' WHERE id=:id RETURNING id,status");
    require(status == "queued" || live, "assignment is not active");
    return q("UPDATE tasks SET memo=CASE status WHEN 'blocked' THEN '' ELSE memo END,"
             "explicit=CASE status WHEN 'blocked' THEN 0 ELSE explicit END,"
             "status=CASE status WHEN 'queued' THEN 'stopped' ELSE 'stopping' END "
             "WHERE id=:id RETURNING id,status");
  }
  if (op == "retry") {
    require(!live && status != "queued" && status != "running" && status != "stopping",
            "already active");
    require(task.front()["session"].empty() || !session_open(task.front()["session"]),
            "open in orc attach, leave that session before retry");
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
// Reduce a Claude hook, Codex notify or Codex rollout entry to the fields Turns needs.
Row turn_event(const string &payload) {
  if (payload.empty())
    return {{"event", ""}};
  auto row = codec().query(R"SQL(SELECT
    CASE coalesce(json_extract(:s,'$.hook_event_name'),json_extract(:s,'$.type'))
      WHEN 'Stop' THEN 'stop' WHEN 'agent-turn-complete' THEN 'stop'
      WHEN 'StopFailure' THEN 'error' WHEN 'UserPromptSubmit' THEN 'busy'
      WHEN 'PreToolUse' THEN CASE WHEN json_extract(:s,'$.agent_id') IS NULL THEN 'busy' ELSE '' END
      WHEN 'Notification' THEN CASE json_extract(:s,'$.notification_type')
        WHEN 'idle_prompt' THEN 'idle' ELSE '' END
      WHEN 'event_msg' THEN CASE
        WHEN json_extract(:s,'$.payload.type') != 'task_complete' THEN 'busy'
        WHEN json_extract(:s,'$.payload.error') IS NULL THEN 'stop' ELSE 'error' END
      ELSE '' END AS event,
    coalesce(json_extract(:s,'$.session_id'),json_extract(:s,'$."thread-id"'),'') AS session,
    coalesce(json_extract(:s,'$.last_assistant_message'),
             json_extract(:s,'$."last-assistant-message"'),
             json_extract(:s,'$.payload.error.message'),'') AS message,
    coalesce(json_extract(:s,'$.error'),'') AS error,
    coalesce(json_extract(:s,'$."input-messages"[0]'),'') AS prompt,
    (SELECT count(*) FROM json_each(:s,'$.background_tasks')
       WHERE coalesce(json_extract(value,'$.status'),'') NOT IN
         ('completed','failed','killed','stopped','cancelled'))
    + (SELECT count(*) FROM json_each(:s,'$.session_crons')) AS pending)SQL", {{"s", payload}}).at(0);
  for (auto &[key, value] : row)
    std::erase(value, '\0');
  return row;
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
  project_name(req.at("project"));
  for (auto &[key, value] : req)
    require(value.size() <= (key == "chunk" ? 2 * log_batch : 65536), "field too large");
  require(req["tags"].size() <= 1024, "too many tags");
  auto &db = database();
  const auto &op = req.at("op");
  bool read = op == "claim" || op == "status" || op == "doctor" || op == "capabilities" || op == "events" ||
              op == "list" || op == "inbox" || op == "thread" || op == "show" || op == "logs" ||
              op == "runs" || op == "workers";
  bool committed = false;
  db.script(read ? "BEGIN" : "BEGIN IMMEDIATE");
  try {
    // Readers normally use a WAL snapshot without taking the single writer lock.
    // Reopen as a writer instead of upgrading a potentially stale snapshot.
    // No claim is made from a read snapshot. Only an unchanged, idle
    // registration can finish without reopening under the writer lock.
    bool needs_writer = false;
    if (op == "claim") {
      req.try_emplace("host", "");
      needs_writer = db.query(fresh_worker, req).empty() || !db.query(queued_work, req).empty();
    }
    if (read && (needs_writer ||
        !db.query("SELECT 1 FROM runs WHERE status='running' AND expires<=CAST(strftime('%s','now') AS INTEGER) LIMIT 1")
             .empty())) {
      db.script("ROLLBACK");
      db.script("BEGIN IMMEDIATE");
      read = false;
    }
    if (!read)
      expire(db);
    auto result = handle(db, req, restricted_worker, read);
    db.script("COMMIT");
    committed = true;
    if ((op == "assign" || op == "chat" || op == "retry") && !result.front().contains("replayed") &&
        !launch(req.at("project"))) {
      result.front()["warning"] = "launcher failed, assignment queued";
      // Never turn a committed assignment into a failed response.
      try {
        db.query("INSERT INTO events(task,kind) SELECT id,'launcher failed' FROM tasks "
                 "WHERE id=:id AND status='queued'", result.front());
      } catch (const std::exception &e) {
        std::cerr << "orc: cannot record launcher failure: " << e.what() << '\n';
      }
    }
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
      require(project.empty() || req["all"] != "1", "project access denied");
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
  if (host.empty()) {
    try {
      return dispatch(std::move(p));
    } catch (const std::runtime_error &e) {
      if (e.what() == superseded)
        throw Superseded(superseded);
      throw;
    }
  }
  return exchange_ssh(host, project, op, json(p) + "\n");
}
} // namespace orc
