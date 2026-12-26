// Human output. --json and piped logs never pass through here.
#include "display.hpp"
#include <cctype>
#include <cstdio>
#include <ctime>
#include <set>
#include <sys/ioctl.h>
#include <unistd.h>

namespace orc {
namespace {
struct Range {
  char32_t lo, hi;
};
// Combining marks and other characters that take no column.
const Range zero_width[] = {
    {0x0300, 0x036F}, {0x0483, 0x0489}, {0x0591, 0x05BD}, {0x05BF, 0x05BF}, {0x05C1, 0x05C2},
    {0x05C4, 0x05C5}, {0x05C7, 0x05C7}, {0x0610, 0x061A}, {0x064B, 0x065F}, {0x0670, 0x0670},
    {0x06D6, 0x06DC}, {0x06DF, 0x06E4}, {0x06E7, 0x06E8}, {0x06EA, 0x06ED}, {0x0900, 0x0902},
    {0x093A, 0x093A}, {0x093C, 0x093C}, {0x0941, 0x0948}, {0x094D, 0x094D}, {0x0951, 0x0957},
    {0x0E31, 0x0E31}, {0x0E34, 0x0E3A}, {0x0E47, 0x0E4E}, {0x1AB0, 0x1AFF}, {0x1DC0, 0x1DFF},
    {0x200B, 0x200F}, {0x2060, 0x2064}, {0x20D0, 0x20FF}, {0xFE00, 0xFE0F}, {0xFE20, 0xFE2F},
    {0xFEFF, 0xFEFF}, {0x1F3FB, 0x1F3FF}, {0xE0000, 0xE0FFF},
};
// East Asian wide and emoji presentation characters that take two columns.
const Range wide[] = {
    {0x1100, 0x115F},   {0x231A, 0x231B},   {0x2329, 0x232A},   {0x23E9, 0x23EC},
    {0x23F0, 0x23F0},   {0x23F3, 0x23F3},   {0x25FD, 0x25FE},   {0x2614, 0x2615},
    {0x2648, 0x2653},   {0x267F, 0x267F},   {0x2693, 0x2693},   {0x26A1, 0x26A1},
    {0x26AA, 0x26AB},   {0x26BD, 0x26BE},   {0x26C4, 0x26C5},   {0x26CE, 0x26CE},
    {0x26D4, 0x26D4},   {0x26EA, 0x26EA},   {0x26F2, 0x26F3},   {0x26F5, 0x26F5},
    {0x26FA, 0x26FA},   {0x26FD, 0x26FD},   {0x2705, 0x2705},   {0x270A, 0x270B},
    {0x2728, 0x2728},   {0x274C, 0x274C},   {0x274E, 0x274E},   {0x2753, 0x2755},
    {0x2757, 0x2757},   {0x2795, 0x2797},   {0x27B0, 0x27B0},   {0x27BF, 0x27BF},
    {0x2B1B, 0x2B1C},   {0x2B50, 0x2B50},   {0x2B55, 0x2B55},   {0x2E80, 0x303E},
    {0x3041, 0x33FF},   {0x3400, 0x4DBF},   {0x4E00, 0x9FFF},   {0xA000, 0xA4CF},
    {0xA960, 0xA97F},   {0xAC00, 0xD7A3},   {0xF900, 0xFAFF},   {0xFE10, 0xFE19},
    {0xFE30, 0xFE6F},   {0xFF00, 0xFF60},   {0xFFE0, 0xFFE6},   {0x16FE0, 0x16FE4},
    {0x17000, 0x18AFF}, {0x1B000, 0x1B2FF}, {0x1F004, 0x1F004}, {0x1F0CF, 0x1F0CF},
    {0x1F18E, 0x1F18E}, {0x1F191, 0x1F19A}, {0x1F200, 0x1F251}, {0x1F300, 0x1F64F},
    {0x1F680, 0x1F6FF}, {0x1F7E0, 0x1F7EB}, {0x1F90C, 0x1F9FF}, {0x1FA70, 0x1FAFF},
    {0x20000, 0x2FFFD}, {0x30000, 0x3FFFD},
};
template <size_t N> bool within(const Range (&table)[N], char32_t c) {
  for (const auto &r : table)
    if (c >= r.lo && c <= r.hi)
      return true;
  return false;
}
bool bidi_control(char32_t c) { return (c >= 0x202A && c <= 0x202E) || (c >= 0x2066 && c <= 0x2069); }

// Skip a CSI body that starts at i. Stops without swallowing anything unusual.
size_t skip_csi(std::string_view s, size_t i) {
  for (size_t j = i; j < s.size(); ++j) {
    auto b = static_cast<unsigned char>(s[j]);
    if (b >= 0x40 && b <= 0x7E)
      return j + 1; // final byte
    if (b < 0x20 || b > 0x7E)
      return j; // not part of a CSI: keep it
  }
  return s.size();
}
// Skip an OSC, DCS or similar string. An unterminated one only loses its introducer.
size_t skip_string(std::string_view s, size_t i) {
  for (size_t j = i; j < s.size(); ++j) {
    auto b = static_cast<unsigned char>(s[j]);
    if (b == 0x07)
      return j + 1;
    if (b == 0x1B)
      return j + 1 < s.size() && s[j + 1] == '\\' ? j + 2 : j;
    if (b == 0xC2 && j + 1 < s.size() && static_cast<unsigned char>(s[j + 1]) == 0x9C)
      return j + 2;
  }
  return i;
}
size_t skip_escape(std::string_view s, size_t i) {
  // s[i] is ESC.
  size_t j = i + 1;
  if (j >= s.size())
    return j;
  auto c = static_cast<unsigned char>(s[j]);
  if (c == '[')
    return skip_csi(s, j + 1);
  if (c == ']' || c == 'P' || c == 'X' || c == '^' || c == '_')
    return skip_string(s, j + 1);
  if (c < 0x20)
    return j; // ESC followed by a control: drop the ESC only
  while (c >= 0x20 && c <= 0x2F && j + 1 < s.size())
    c = static_cast<unsigned char>(s[++j]);
  return j + 1;
}

size_t cut_at(std::string_view s, int width) {
  int w = 0;
  size_t i = 0;
  while (i < s.size()) {
    size_t start = i;
    int cw = codepoint_width(next_codepoint(s, i));
    if (w + cw > width)
      return start ? start : i;
    w += cw;
  }
  return s.size();
}

const string &get(const Row &r, const char *key) {
  static const string none;
  auto it = r.find(key);
  return it == r.end() ? none : it->second;
}
long to_long(const string &s, long fallback = -1) {
  long n = 0;
  auto [p, ec] = std::from_chars(s.data(), s.data() + s.size(), n);
  return ec == std::errc{} && p == s.data() + s.size() && !s.empty() ? n : fallback;
}
std::vector<string> split(const string &s, char sep) {
  std::vector<string> out;
  size_t i = 0;
  while (i <= s.size()) {
    size_t e = s.find(sep, i);
    if (e == string::npos)
      e = s.size();
    if (e > i)
      out.push_back(s.substr(i, e - i));
    i = e + 1;
  }
  return out;
}
string join(const std::vector<string> &items, const string &sep) {
  string out;
  for (const auto &s : items)
    out += (out.empty() ? "" : sep) + s;
  return out;
}
string plural(long n, const string &word) { return to_string(n) + " " + word + (n == 1 ? "" : "s"); }
string bytes_text(long b) {
  const char *units[] = {"B", "KiB", "MiB", "GiB", "TiB"};
  double v = double(b);
  int u = 0;
  while (v >= 1024 && u < 4) {
    v /= 1024;
    ++u;
  }
  char buf[32];
  std::snprintf(buf, sizeof buf, u ? "%.1f %s" : "%.0f %s", v, units[u]);
  return buf;
}
string ago_seconds(long d) {
  if (d < 5)
    return "just now";
  if (d < 60)
    return to_string(d) + "s ago";
  if (d < 3600)
    return to_string(d / 60) + "m ago";
  if (d < 86400)
    return to_string(d / 3600) + "h ago";
  return to_string(d / 86400) + "d ago";
}
string capitalize(string s) {
  if (!s.empty() && s[0] >= 'a' && s[0] <= 'z')
    s[0] = char(s[0] - 'a' + 'A');
  if (!s.empty() && s.back() != '.' && s.back() != '?' && s.back() != '!')
    s += '.';
  return s;
}
string status_sgr(const string &s) {
  if (s == "running")
    return "36";
  if (s == "blocked")
    return "1;33";
  if (s == "review")
    return "35";
  if (s == "completed")
    return "32";
  if (s == "failed" || s == "lost" || s == "launcher failed")
    return "31";
  if (s == "stopped" || s == "stopping")
    return "2";
  return "";
}
string state_sgr(const string &s) {
  if (s == "available")
    return "32";
  if (s == "full")
    return "33";
  if (s == "stale")
    return "2";
  if (s == "provider backoff")
    return "31";
  return "";
}
string machine_of(const Row &r) {
  if (!get(r, "worker").empty())
    return get(r, "worker");
  for (const auto &tag : split(get(r, "tags"), ','))
    if (tag.size() > 1 && tag[0] == '@')
      return tag.substr(1);
  return "any";
}
string requirements(const Row &r) {
  std::vector<string> out;
  for (const auto &tag : split(get(r, "tags"), ','))
    if (tag[0] != '@')
      out.push_back(tag);
  return join(out, ", ");
}
// Commit hashes in operational results become ten characters unless --verbose.
string short_hashes(const string &s, const Style &st) {
  if (st.verbose)
    return s;
  string out;
  size_t i = 0;
  while (i < s.size()) {
    size_t j = i;
    while (j < s.size() && ((s[j] >= '0' && s[j] <= '9') || (s[j] >= 'a' && s[j] <= 'f')))
      ++j;
    if (j == i)
      out += s[i++];
    else {
      out.append(s, i, j - i >= 40 ? 10 : j - i);
      i = j;
    }
  }
  return out;
}
// First line of a prompt without Markdown heading marks.
string headline(const string &prompt) {
  string line = first_line(prompt);
  size_t i = line.find_first_not_of("# ");
  return i == string::npos ? "" : line.substr(i);
}
int nonblank_lines(const string &text) {
  int n = 0;
  for (const auto &l : split(clean(text, true), '\n'))
    if (l.find_first_not_of(' ') != string::npos)
      ++n;
  return n;
}

// Tables: aligned columns, one flexible column takes what the terminal has left.
struct Cell {
  string text, sgr;
};
struct Col {
  string head;
  bool right = false;
  int drop = 0; // dropped on narrow terminals, highest first
  bool flex = false;
  int cap = 32;
};
struct TRow {
  string heading;
  std::vector<Cell> cells;
};
void table(std::ostream &out, const Style &st, const std::vector<Col> &cols,
           const std::vector<TRow> &rows, bool header = true, int indent = 0) {
  const size_t n = cols.size();
  std::vector<int> w(n, 0);
  std::vector<bool> on(n, true);
  int flex = -1;
  for (size_t i = 0; i < n; ++i) {
    int head = header ? text_width(cols[i].head) : 0;
    w[i] = head;
    for (const auto &r : rows)
      if (r.heading.empty() && i < r.cells.size())
        w[i] = std::max(w[i], text_width(r.cells[i].text));
    if (cols[i].flex)
      flex = int(i);
    else
      w[i] = std::min(w[i], std::max(cols[i].cap, head));
  }
  auto used = [&] {
    int total = indent, count = 0;
    for (size_t i = 0; i < n; ++i)
      if (on[i]) {
        ++count;
        if (int(i) != flex)
          total += w[i];
      }
    return total + 2 * std::max(0, count - 1);
  };
  for (;;) {
    int room = st.width - used();
    if (flex >= 0 ? room >= std::min(w[flex], 24) : room >= 0)
      break;
    int victim = -1;
    for (size_t i = 0; i < n; ++i)
      if (on[i] && cols[i].drop > 0 && (victim < 0 || cols[i].drop > cols[victim].drop))
        victim = int(i);
    if (victim < 0)
      break;
    on[victim] = false;
  }
  if (flex >= 0)
    w[flex] = std::max(std::min(w[flex], st.width - used()),
                       std::max(8, header ? text_width(cols[flex].head) : 0));
  int last = -1;
  for (size_t i = 0; i < n; ++i)
    if (on[i])
      last = int(i);
  auto line = [&](const std::vector<Cell> *cells) {
    string s(indent, ' ');
    bool first = true;
    for (size_t i = 0; i < n; ++i) {
      if (!on[i])
        continue;
      if (!first)
        s += "  ";
      first = false;
      string text = cells ? (i < cells->size() ? (*cells)[i].text : "") : cols[i].head;
      string sgr = cells ? (i < cells->size() ? (*cells)[i].sgr : "") : "1";
      text = fit(text, w[i], st.unicode);
      string gap(std::max(0, w[i] - text_width(text)), ' ');
      if (cols[i].right)
        s += gap + paint(st, sgr, text);
      else
        s += paint(st, sgr, text) + (int(i) == last ? "" : gap);
    }
    while (!s.empty() && s.back() == ' ')
      s.pop_back();
    out << s << '\n';
  };
  if (header)
    line(nullptr);
  bool first = true;
  for (const auto &r : rows) {
    if (!r.heading.empty()) {
      // Headings stay at the margin, with a blank line between sections.
      out << (first ? "" : "\n") << paint(st, "1", r.heading) << '\n';
    } else
      line(&r.cells);
    first = false;
  }
}

// Light Markdown: headings, lists and code blocks, wrapped to the width.
std::vector<string> format_text(const string &raw, int width, const Style &st) {
  std::vector<string> out;
  width = std::max(width, 20);
  const string text = clean(raw, true);
  bool code = false, blank = true;
  size_t pos = 0;
  while (pos <= text.size()) {
    size_t nl = text.find('\n', pos);
    if (nl == string::npos)
      nl = text.size();
    string line = text.substr(pos, nl - pos);
    pos = nl + 1;
    while (!line.empty() && line.back() == ' ')
      line.pop_back();
    const size_t lead = line.find_first_not_of(' ');
    const string body = lead == string::npos ? "" : line.substr(lead);
    if (body.starts_with("```")) {
      code = !code;
      continue;
    }
    if (code) {
      std::string_view rest = line;
      do {
        size_t n = cut_at(rest, width - 2);
        out.push_back("  " + string(rest.substr(0, n)));
        rest.remove_prefix(n);
      } while (!rest.empty());
      blank = false;
      continue;
    }
    if (body.empty()) {
      if (!blank)
        out.push_back("");
      blank = true;
      continue;
    }
    blank = false;
    if (body[0] == '#') {
      size_t h = body.find_first_not_of('#');
      if (h != string::npos && h <= 6 && body[h] == ' ') {
        for (const auto &l : wrap(body.substr(h + 1), width))
          out.push_back(paint(st, "1", l));
        continue;
      }
    }
    size_t marker = 0;
    if ((body[0] == '-' || body[0] == '*' || body[0] == '+') && body.size() > 1 && body[1] == ' ')
      marker = 2;
    else {
      size_t d = 0;
      while (d < body.size() && std::isdigit(static_cast<unsigned char>(body[d])))
        ++d;
      if (d > 0 && d < 4 && d + 1 < body.size() && (body[d] == '.' || body[d] == ')') &&
          body[d + 1] == ' ')
        marker = d + 2;
    }
    if (marker) {
      string bullet = marker == 2 ? (st.unicode ? "• " : "- ") : body.substr(0, marker);
      string first(std::min<size_t>(lead, size_t(width / 2)), ' ');
      string indent(first.size() + size_t(text_width(bullet)), ' ');
      auto lines = wrap(body.substr(marker), std::max(8, width - int(indent.size())));
      for (size_t i = 0; i < lines.size(); ++i)
        out.push_back((i ? indent : first + bullet) + lines[i]);
      continue;
    }
    if (body[0] == '|') {
      out.push_back(line); // tables keep their layout
      continue;
    }
    for (const auto &l : wrap(line, width))
      out.push_back(l);
  }
  while (!out.empty() && out.back().empty())
    out.pop_back();
  return out;
}

void render_list(std::ostream &out, const Style &st, const View &v, const Rows &rows) {
  if (rows.empty()) {
    out << "No jobs yet in " << clean(v.project, false) << ".\n";
    if (st.tty)
      out << paint(st, "2", "Start one: orc run \"describe the task\"") << '\n';
    return;
  }
  const long now = now_seconds();
  bool projects = false;
  for (const auto &r : rows)
    projects = projects || get(r, "project") != v.project;
  std::vector<Col> cols{{"ID", true, 0, false, 8}};
  if (projects)
    cols.push_back({"PROJECT", false, 0, false, 16});
  cols.push_back({"STATUS", false, 0, false, 10});
  cols.push_back({"AGENT", false, 2, false, 12});
  cols.push_back({"MACHINE", false, 3, false, 16});
  cols.push_back({"AGE", false, 1, false, 10});
  cols.push_back({"TITLE", false, 0, true, 0});
  std::vector<TRow> lines;
  for (const auto &r : rows) {
    TRow t;
    t.cells.push_back({clean(get(r, "id"), false), ""});
    if (projects)
      t.cells.push_back({clean(get(r, "project"), false), ""});
    t.cells.push_back({clean(get(r, "status"), false), status_sgr(get(r, "status"))});
    t.cells.push_back({clean(get(r, "agent"), false), ""});
    t.cells.push_back({clean(machine_of(r), false), ""});
    t.cells.push_back({ago(get(r, "created"), now), "2"});
    t.cells.push_back({title_of(get(r, "prompt"), st.unicode), ""});
    lines.push_back(std::move(t));
  }
  table(out, st, cols, lines);
  if (st.tty) {
    if (v.more)
      out << paint(st, "2", "Showing the newest " + to_string(rows.size()) + ". More: orc log --limit 100")
          << '\n';
    out << paint(st, "2", "Details: orc show ID") << '\n';
  }
}

void render_inbox(std::ostream &out, const Style &st, const View &v, const Rows &rows) {
  if (rows.empty()) {
    out << "Your inbox is empty.\n";
    if (st.tty)
      out << paint(st, "2", "Recent jobs: orc log") << '\n';
    return;
  }
  const long now = now_seconds();
  bool projects = v.all;
  std::vector<Col> cols{{"ID", true, 0, false, 8}};
  if (projects)
    cols.push_back({"PROJECT", false, 0, false, 16});
  cols.push_back({"STATUS", false, 0, false, 10});
  cols.push_back({"AGE", false, 2, false, 10});
  cols.push_back({"TITLE", false, 3, false, 28});
  cols.push_back({"MEMO", false, 0, true, 0});
  cols.push_back({"READ IT", false, 1, false, 34});
  std::vector<TRow> lines;
  string section;
  bool needs = false;
  for (const auto &r : rows) {
    const string &s = get(r, "status");
    string want = s == "blocked" ? "Waiting for your answer" : s == "review" ? "Ready for review" : "Recent";
    needs = needs || s == "blocked" || s == "review";
    if (want != section) {
      lines.push_back({want, {}});
      section = want;
    }
    TRow t;
    const string id = clean(get(r, "id"), false);
    const string project = clean(get(r, "project"), false);
    t.cells.push_back({id, ""});
    if (projects)
      t.cells.push_back({project, ""});
    t.cells.push_back({clean(s, false), status_sgr(s)});
    t.cells.push_back({ago(get(r, "created"), now), "2"});
    t.cells.push_back({title_of(get(r, "prompt"), st.unicode), ""});
    t.cells.push_back({first_line(get(r, "memo")), ""});
    t.cells.push_back({"orc show " + id + (project != v.project ? " --project " + project : ""), "2"});
    lines.push_back(std::move(t));
  }
  if (!needs)
    out << "Nothing needs you right now.\n\n";
  table(out, st, cols, lines);
  if (st.tty && v.more)
    out << '\n'
        << paint(st, "2", "Showing " + to_string(rows.size()) + ". More: orc inbox --limit 50") << '\n';
}

std::vector<std::pair<string, string>> next_steps(const Row &t) {
  const string id = get(t, "id"), status = get(t, "status");
  const bool live = get(t, "run_status") == "running";
  std::vector<std::pair<string, string>> s;
  if (status == "queued") {
    s.push_back({"orc workers", "check that a machine can take it"});
    s.push_back({"orc stop " + id, "cancel it"});
  } else if (status == "running") {
    s.push_back({"orc watch " + id, "watch it live"});
    if (get(t, "interactive") == "1")
      s.push_back({"orc attach " + id, "join its terminal"});
    else if (reopens(t))
      s.push_back({"orc attach " + id, "stop it and take over the conversation"});
    s.push_back({"orc stop " + id, "stop it"});
  } else if (status == "blocked" && live) {
    s.push_back({"orc reply " + id + " \"answer\"", "answer and let it continue"});
    s.push_back({"orc stop " + id, "stop it instead"});
  } else if (status == "blocked") {
    s.push_back({"orc retry " + id, "start a new attempt"});
  } else if (status == "review") {
    s.push_back({"orc diff " + id, "read its changes"});
    s.push_back({"orc merge " + id, "merge them into your branch"});
    s.push_back({"orc output " + id, "see what it did"});
    if (reopens(t))
      s.push_back({"orc attach " + id, "reopen the conversation"});
    s.push_back({"orc close " + id, "finish without merging"});
    s.push_back({"orc retry " + id, "run it again"});
  } else if (status == "completed") {
    s.push_back({"orc thread " + id, "read the conversation"});
    s.push_back({"orc output " + id, "see its output"});
    s.push_back({"orc retry " + id, "run it again"});
  } else if (status == "stopping") {
    s.push_back({"orc show " + id, "check again in a few seconds"});
  } else {
    s.push_back({"orc output " + id, "see why it ended"});
    if (reopens(t))
      s.push_back({"orc attach " + id, "reopen the conversation and save its files"});
    s.push_back({"orc runs " + id, "every attempt"});
    s.push_back({"orc retry " + id, "try again"});
  }
  return s;
}

void render_show(std::ostream &out, const Style &st, const View &v, const Rows &rows) {
  if (rows.empty())
    return;
  const Row &t = rows.front();
  const long now = now_seconds();
  const string id = clean(get(t, "id"), false), status = get(t, "status");
  const int width = std::min(st.width, 100);
  Row run;
  if (v.client && !v.agent && !get(t, "run").empty()) {
    try {
      for (int skip = 0; skip < 1200; skip += 12) {
        auto page = v.client->ask("runs", {{"id", get(t, "id")}, {"run", get(t, "run")},
                                           {"skip", to_string(skip)}});
        for (const auto &r : page)
          if (get(r, "id") == get(t, "run"))
            run = r;
        // Older coordinators ignore the run filter and still need paging.
        if (!run.empty() || page.size() < 12)
          break;
      }
    } catch (const std::exception &) {
      // An older coordinator or a restricted caller: show what we have.
    }
  }
  string head = headline(get(t, "prompt"));
  if (head.empty())
    head = "(empty prompt)";
  const string label = "#" + id + "  ";
  auto lines = wrap(head, std::max(20, width - int(label.size())));
  for (size_t i = 0; i < lines.size() && i < 3; ++i) {
    string l = lines[i];
    if (i == 2 && lines.size() > 3)
      l += st.unicode ? " …" : " ...";
    out << (i == 0 ? paint(st, "1", label) : string(label.size(), ' ')) << paint(st, "1", l) << '\n';
  }
  auto field = [&](const char *name, const string &value, const string &sgr) {
    if (value.empty())
      return;
    out << "  " << paint(st, "2", pad(name, 9)) << paint(st, sgr, fit(value, std::max(10, st.width - 11), st.unicode))
        << '\n';
  };
  const bool live = get(t, "run_status") == "running";
  string state = clean(status, false);
  if (status == "blocked")
    state += live ? ", waiting for your answer" : ", but its run has ended";
  else if (status == "review")
    state += ", waiting for your review";
  field("Status", state, status_sgr(status));
  field("Agent", clean(get(t, "agent"), false), "");
  field("Model", clean(get(t, "model"), false), "");
  string machine = clean(machine_of(t), false);
  if (get(t, "worker").empty())
    machine = machine == "any" ? "first free worker" : "waiting for " + machine;
  field("Machine", machine, "");
  const long started = to_long(get(run, "started")), finished = to_long(get(run, "finished"));
  string when;
  if (status == "queued" || get(t, "run").empty())
    when = "queued " + ago(get(t, "created"), now);
  else if (started > 0 && finished > 0)
    when = "ran " + span(finished - started) + ", finished " + ago(get(run, "finished"), now);
  else if (started > 0)
    when = "running for " + span(now - started);
  else
    when = "created " + ago(get(t, "created"), now);
  field("Time", when, "");
  field("Branch", clean(get(t, "branch"), false), "");
  field("Requires", clean(requirements(t), false), "");
  const string result = first_line(get(t, "detail"));
  if (result != first_line(get(t, "memo")))
    field("Result", short_hashes(result, st), "");
  if (!get(t, "memo").empty()) {
    out << '\n' << paint(st, "1", status == "blocked" ? "Question" : "Memo") << '\n';
    for (const auto &l : format_text(get(t, "memo"), width - 2, st))
      out << (l.empty() ? "" : "  " + l) << '\n';
  } else if (status == "queued" || status == "running")
    out << '\n' << paint(st, "2", "No memo yet.") << '\n';
  const bool long_prompt = nonblank_lines(get(t, "prompt")) > 1 || lines.size() > 3;
  if (v.prompt) {
    out << '\n' << paint(st, "1", "Prompt") << '\n';
    for (const auto &l : wrap(clean(get(t, "prompt"), true), width - 2))
      out << (l.empty() ? "" : "  " + l) << '\n';
  }
  if (!v.agent) {
    auto steps = next_steps(t);
    if (!v.prompt && long_prompt)
      steps.push_back({"orc show " + id + " --prompt", "read the whole prompt"});
    out << '\n' << paint(st, "1", "Next") << '\n';
    int cw = 0;
    for (const auto &s : steps)
      cw = std::max(cw, text_width(s.first));
    cw = std::min(cw, 40);
    for (const auto &[cmd, why] : steps) {
      if (st.width - cw - 4 >= 16)
        out << "  " << pad(cmd, cw) << "  " << paint(st, "2", fit(why, st.width - cw - 4, st.unicode)) << '\n';
      else
        out << "  " << cmd << "\n    " << paint(st, "2", why) << '\n';
    }
  }
  if (st.verbose) {
    out << '\n' << paint(st, "1", "Details") << '\n';
    for (const auto &[k, val] : t)
      if (!val.empty() && k != "prompt" && k != "memo")
        out << "  " << pad(clean(k, false), 14) << fit(clean(val, false), std::max(10, st.width - 16), st.unicode) << '\n';
    for (const auto &[k, val] : run)
      if (!val.empty() && k != "detail")
        out << "  " << pad("run." + clean(k, false), 14) << fit(clean(val, false), std::max(10, st.width - 16), st.unicode)
            << '\n';
  }
}

void render_thread(std::ostream &out, const Style &st, const View &v, const Rows &rows) {
  if (rows.empty()) {
    out << "No messages yet.\n";
    return;
  }
  const long now = now_seconds();
  const int width = std::min(st.width, 100);
  bool first = true;
  for (const auto &r : rows) {
    const string &sender = get(r, "sender");
    string who = clean(sender, false);
    if (sender == "human")
      who = v.agent ? "human" : "you";
    else if (sender == "human/resume")
      who = v.agent ? "human, resuming" : "you, resuming";
    else if (sender.starts_with("run-"))
      who = "agent (run " + clean(sender.substr(4), false) + ")";
    out << (first ? "" : "\n") << paint(st, "1", who) << paint(st, "2", "  " + ago(get(r, "created"), now)) << '\n';
    for (const auto &l : format_text(get(r, "body"), width - 2, st))
      out << (l.empty() ? "" : "  " + l) << '\n';
    first = false;
  }
}

void workers_table(std::ostream &out, const Style &st, const Rows &rows, bool header, int indent) {
  std::vector<Col> cols{{"NAME", false, 0, false, 24}, {"STATE", false, 0, false, 34},
                        {"FREE", true, 0, false, 7},   {"AGENTS", false, 2, false, 24},
                        {"TAGS", false, 3, false, 20}, {"SEEN", false, 1, false, 12}};
  if (st.verbose)
    cols.push_back({"HOST", false, 4, false, 24});
  std::vector<TRow> lines;
  for (const auto &w : rows) {
    string state = get(w, "state");
    if (!get(w, "deferred_agents").empty() && state != "provider backoff")
      state += " (" + get(w, "deferred_agents") + " backing off)";
    const long age = to_long(get(w, "age"));
    TRow t;
    t.cells = {{clean(get(w, "name"), false), ""},
               {clean(state, false), state_sgr(get(w, "state"))},
               {clean(get(w, "free") + "/" + get(w, "slots"), false), ""},
               {clean(get(w, "agent"), false), ""},
               {clean(get(w, "tags"), false), "2"},
               {age >= 0 ? ago_seconds(age) : "", "2"}};
    if (st.verbose)
      t.cells.push_back({clean(get(w, "host"), false), ""});
    lines.push_back(std::move(t));
  }
  table(out, st, cols, lines, header, indent);
}

void render_workers(std::ostream &out, const Style &st, const View &v, const Rows &rows) {
  if (rows.empty()) {
    out << "No machine has joined " << clean(v.project, false) << " yet.\n";
    if (st.tty)
      out << paint(st, "2", "How to start one: orc help worker") << '\n';
    return;
  }
  workers_table(out, st, rows, true, 0);
}

void render_runs(std::ostream &out, const Style &st, const View &v, const Rows &rows) {
  if (rows.empty()) {
    out << "Job " << clean(get(v.request, "id"), false) << " has not run yet.\n";
    return;
  }
  const long now = now_seconds();
  std::vector<Col> cols{{"RUN", true, 0, false, 8},      {"STATUS", false, 0, false, 10},
                        {"MACHINE", false, 3, false, 20}, {"STARTED", false, 2, false, 12},
                        {"TOOK", false, 1, false, 12},    {"RESULT", false, 0, true, 0}};
  if (st.verbose) {
    cols.push_back({"BRANCH", false, 5, false, 64});
    cols.push_back({"BASE", false, 4, false, 12});
  }
  std::vector<TRow> lines;
  for (const auto &r : rows) {
    const long started = to_long(get(r, "started")), finished = to_long(get(r, "finished"));
    string took;
    if (started > 0 && finished > 0)
      took = span(finished - started);
    else if (started > 0 && get(r, "status") == "running")
      took = span(now - started) + " so far";
    TRow t;
    t.cells = {{clean(get(r, "id"), false), ""},
               {clean(get(r, "status"), false), status_sgr(get(r, "status"))},
               {clean(get(r, "worker"), false), ""},
               {ago(get(r, "started"), now), "2"},
               {took, ""},
               {short_hashes(first_line(get(r, "detail")), st), ""}};
    if (st.verbose) {
      t.cells.push_back({clean(get(r, "branch"), false), ""});
      t.cells.push_back({clean(get(r, "actual_base").substr(0, 12), false), "2"});
    }
    lines.push_back(std::move(t));
  }
  table(out, st, cols, lines);
}

void render_events(std::ostream &out, const Style &st, const Rows &rows) {
  if (rows.empty()) {
    out << "No events.\n";
    return;
  }
  const long now = now_seconds();
  std::vector<Col> cols{{"WHEN", false, 0, false, 14}, {"EVENT", false, 0, true, 0}, {"RUN", true, 1, false, 8}};
  std::vector<TRow> lines;
  for (const auto &r : rows) {
    string kind = get(r, "kind");
    if (kind.starts_with("base ") && !st.verbose)
      kind = "base commit updated";
    TRow t;
    t.cells = {{ago(get(r, "created"), now), "2"},
               {clean(kind, false), status_sgr(kind)},
               {clean(get(r, "run"), false), ""}};
    lines.push_back(std::move(t));
  }
  table(out, st, cols, lines);
}

void render_pairs(std::ostream &out, const Style &st, const Rows &rows) {
  for (const auto &r : rows) {
    size_t w = 0;
    for (const auto &[k, val] : r)
      if (!val.empty())
        w = std::max(w, k.size());
    for (const auto &[k, val] : r) {
      if (val.empty() || (!st.verbose && (k == "revision" || k == "client_revision")))
        continue;
      out << paint(st, "2", pad(clean(k, false), int(w))) << "  " << clean(val, false) << '\n';
    }
  }
}

void render_status(std::ostream &out, const Style &st, const View &v, const Rows &rows) {
  if (rows.empty())
    return;
  const Row &info = rows.front();
  const Rows workers(rows.begin() + 1, rows.end());
  const long now = now_seconds();
  const bool doctor = v.op == "doctor";
  const string dot = st.unicode ? " · " : " - ";
  auto count = [&](const string &s) { return to_long(get(info, ("tasks_" + s).c_str()), 0); };

  Rows recent, inbox;
  if (v.client && !doctor) {
    try {
      std::set<string> seen;
      Row q{{"limit", "12"}};
      const bool active = count("running") || count("stopping") || count("queued");
      for (int page = 0; active && page < 4; ++page) {
        auto got = v.client->ask("list", q);
        bool fresh = false;
        for (const auto &r : got)
          if (seen.insert(get(r, "id")).second) {
            recent.push_back(r);
            fresh = true;
          }
        if (got.size() < 12 || !fresh)
          break;
        q["cursor"] = get(got.back(), "id");
      }
      if (count("blocked") || count("review"))
        inbox = v.client->ask("inbox", {{"limit", "12"}});
    } catch (const std::exception &) {
      // The counts below still come from the status row.
    }
  }

  struct Note {
    string text, fix;
    bool bad;
  };
  std::vector<Note> notes;
  long free_slots = 0;
  bool on_demand = get(info, "routing").find("on demand") != string::npos;
  int stale = 0;
  std::vector<string> stale_names;
  for (const auto &w : workers) {
    free_slots += to_long(get(w, "free"), 0);
    if (get(w, "state") == "on-demand")
      on_demand = true;
    else if (get(w, "liveness") == "stale" && ++stale <= 3)
      stale_names.push_back(clean(get(w, "name"), false));
  }
  const long queued = count("queued");
  if (queued > 0 && free_slots == 0 && !on_demand)
    notes.push_back({plural(queued, "job") + " waiting, but no machine has a free slot", "orc workers", true});
  if (workers.empty() && !on_demand)
    notes.push_back({"No machine has joined this project yet", "orc help worker", false});
  if (stale)
    notes.push_back({"Not heard from " + join(stale_names, ", ") +
                         (stale > 3 ? " and " + to_string(stale - 3) + " more" : "") + " for over a minute",
                     "check the worker service on that machine", false});
  if (get(info, "build_match") == "no") {
    const string there = clean(get(info, "version"), false);
    notes.push_back({there == ORC_VERSION ? "The server runs a different build of orc " + there
                                         : "The server runs orc " + there + ", this is orc " ORC_VERSION,
                     "orc login " + clean(v.coordinator, false), false});
  }
  const long disk = to_long(get(info, "disk_free_bytes"), -1);
  if (doctor) {
    if (get(info, "integrity") != "ok")
      notes.push_back({"Database check failed: " + clean(get(info, "integrity"), false),
                       "restore a backup, see README section Deployment and recovery", true});
    if (!get(info, "journal").empty() && get(info, "journal") != "wal")
      notes.push_back({"The database is not in WAL mode", "check ORC_HOME is on local Linux storage", false});
    if (get(info, "backup") == "never" || get(info, "backup") == "STALE")
      notes.push_back({get(info, "backup") == "never" ? "This database has never been backed up"
                                                      : "The last backup is " + ago(get(info, "last_backup"), now_seconds()),
                       "run orc init again", true});
    if (disk >= 0 && disk < (1L << 30))
      notes.push_back({"Only " + bytes_text(disk) + " free on the server's disk",
                       "free space or archive old runs (scripts/maintenance.py gc)", true});
  }
  bool bad = false;
  for (const auto &n : notes)
    bad = bad || n.bad;
  const string where = v.coordinator == "local" ? "this computer" : clean(v.coordinator, false);
  out << paint(st, "1", clean(v.project, false)) << dot << where << dot
      << (bad ? paint(st, "1;33", "needs attention") : paint(st, "32", "healthy")) << '\n';
  for (const auto &n : notes) {
    out << "  " << (n.bad ? paint(st, "33", "!") : paint(st, "2", "-")) << ' ' << n.text << '\n';
    if (!n.fix.empty())
      out << "    " << paint(st, "2", "try: " + n.fix) << '\n';
  }

  if (doctor) {
    const std::vector<std::pair<string, string>> checks{
        {"Database", get(info, "integrity") == "ok" ? "ok" : clean(get(info, "integrity"), false)},
        {"Journal", clean(get(info, "journal"), false)},
        {"Backup", get(info, "backup") == "ok" ? ago(get(info, "last_backup"), now_seconds()) : clean(get(info, "backup"), false)},
        {"Disk free", disk >= 0 ? bytes_text(disk) : ""},
        {"Schema", "version " + clean(get(info, "schema"), false)},
        {"Build", get(info, "build_match") == "yes" ? "same as this orc" : "differs from this orc"},
        {"Routing", clean(get(info, "routing"), false)},
    };
    out << '\n' << paint(st, "1", "Checks") << '\n';
    for (const auto &[k, val] : checks)
      if (!val.empty())
        out << "  " << paint(st, "2", pad(k, 10)) << val << '\n';
  } else {
    std::vector<TRow> lines;
    auto add = [&](const string &heading, long total, const Rows &from, auto pick, const string &more) {
      if (total <= 0)
        return;
      lines.push_back({heading + " (" + to_string(total) + ")", {}});
      long listed = 0;
      for (const auto &r : from) {
        if (!pick(r))
          continue;
        if (listed == 5)
          break;
        ++listed;
        string title = title_of(get(r, "prompt"), st.unicode);
        if (get(r, "status") == "blocked" && !get(r, "memo").empty())
          title = first_line(get(r, "memo"));
        TRow t;
        t.cells = {{clean(get(r, "id"), false), ""},
                   {clean(get(r, "status"), false), status_sgr(get(r, "status"))},
                   {clean(get(r, "agent"), false), ""},
                   {clean(machine_of(r), false), ""},
                   {ago(get(r, "created"), now), "2"},
                   {title, ""}};
        lines.push_back(std::move(t));
      }
      if (total > listed) {
        TRow t;
        t.cells = {{"", ""}, {"", ""}, {"", ""}, {"", ""}, {"", ""},
                   {"+" + to_string(total - listed) + " more: " + more, "2"}};
        lines.push_back(std::move(t));
      }
    };
    add("Needs you", count("blocked") + count("review"), inbox,
        [](const Row &r) { return get(r, "status") == "blocked" || get(r, "status") == "review"; }, "orc inbox");
    add("Running", count("running") + count("stopping"), recent,
        [](const Row &r) { return get(r, "status") == "running" || get(r, "status") == "stopping"; }, "orc log");
    add("Waiting", queued, recent, [](const Row &r) { return get(r, "status") == "queued"; }, "orc log");
    out << '\n';
    if (lines.empty())
      out << "Nothing is running, waiting or needs you.\n";
    else {
      const std::vector<Col> cols{{"ID", true, 0, false, 8},       {"STATUS", false, 0, false, 10},
                                  {"AGENT", false, 2, false, 12},  {"MACHINE", false, 3, false, 16},
                                  {"AGE", false, 1, false, 10},    {"TITLE", false, 0, true, 0}};
      table(out, st, cols, lines, false, 2);
    }
  }
  if (!workers.empty()) {
    out << '\n' << paint(st, "1", "Machines") << '\n';
    workers_table(out, st, workers, false, 2);
  }
  if (!doctor) {
    std::vector<string> done;
    for (const string s : {"completed", "failed", "stopped", "lost"})
      if (count(s) > 0)
        done.push_back(to_string(count(s)) + " " + s);
    if (!done.empty())
      out << '\n' << paint(st, "2", "Finished: " + join(done, ", ")) << '\n';
  }
  if (st.verbose) {
    out << '\n' << paint(st, "1", "Details") << '\n';
    for (const auto &[k, val] : info)
      if (!val.empty())
        out << "  " << pad(clean(k, false), 16) << clean(val, false) << '\n';
  }
  if (v.home) {
    out << '\n' << paint(st, "1", "Common commands") << '\n';
    const std::pair<const char *, const char *> common[] = {
        {"orc run \"PROMPT\"", "start a job"},  {"orc inbox", "reports from agents"},
        {"orc log", "all jobs"},               {"orc show ID", "read one job"},
        {"orc diff ID", "what it changed"},          {"orc merge ID", "take its changes"}};
    for (const auto &[cmd, why] : common)
      out << "  " << pad(cmd, 22) << paint(st, "2", why) << '\n';
  }
}

void render_ack(std::ostream &out, const Style &st, const View &v, const Rows &rows) {
  const string &op = v.op;
  const string id = clean(get(v.request, "id"), false);
  const Row first = rows.empty() ? Row{} : rows.front();
  auto warn = [&] {
    if (!get(first, "warning").empty())
      out << "  " << paint(st, "33", "Saved, but no worker started yet. It runs when a worker next polls.") << '\n';
  };
  if (op == "assign") {
    const string n = clean(get(first, "id"), false);
    if (get(first, "replayed") == "1")
      out << "Job " << n << " was already submitted with this request ID. It is "
          << clean(get(first, "status"), false) << ".\n";
    else
      out << "Queued job " << n << ": "
          << fit(title_of(get(v.request, "prompt"), st.unicode), std::max(20, st.width - 20), st.unicode) << '\n';
    if (!v.note.empty())
      out << "  " << paint(st, "33", v.note) << '\n';
    warn();
    if (st.tty)
      out << paint(st, "2", "Follow it: orc show " + n + "  or  orc output " + n + " --follow") << '\n';
  } else if (op == "retry") {
    out << "Job " << id << " is queued again.\n";
    warn();
  } else if (op == "stop")
    out << (get(first, "status") == "stopped" ? "Stopped job " + id + " before it started.\n"
                                              : "Stopping job " + id + ". It ends within a few seconds.\n");
  else if (op == "send")
    out << "Note saved in job " << id << "'s thread. "
        << (v.note.empty() ? "It is not waiting for an answer, so the agent is not told." : clean(v.note, false)) << '\n';
  else if (op == "resume")
    out << "Job " << id << " continues with your answer.\n";
  else if (op == "resolve")
  {
    out << (get(first, "status") == "stopping" ? "Stopping chat " : "Closed job ") << id << ".\n";
    if (!v.note.empty())
      out << clean(v.note, false) << ".\n";
  }
  else if (op == "block")
    out << (v.agent ? string("The human answered. Read it with: \"$ORC_BIN\" thread\n")
                    : "Paused job " + id + ". Continue it with: orc reply " + id + " \"answer\"\n");
  else if (op == "memo")
    out << "Memo saved" << (id.empty() ? "" : " on job " + id) << ".\n";
  else if (op == "reply")
    out << "Posted to " << (id.empty() ? "this job" : "job " + id) << "'s thread.\n";
  else if (op == "init") {
    const bool here = v.coordinator == "local";
    out << "Project " << clean(v.project, false) << " is ready. Its jobs run on "
        << (here ? "this computer" : clean(v.coordinator, false)) << (!here && v.shown == 1 ? " and this computer" : "")
        << ".\n";
    if (v.shown == 2)
      out << "Nothing runs jobs on this computer yet. Start a worker yourself, for example:\n"
          << "  orc worker --agent claude -- claude -p --permission-mode acceptEdits '{prompt}'\n";
    if (st.tty)
      out << paint(st, "2", "Next: orc run \"describe the task\"") << '\n';
  } else
    render_pairs(out, st, rows);
}

struct Hint {
  string sentence, fix, label = "try";
};
string usage_of(const string &op) {
  auto *c = find_command(op);
  return c ? c->usage : "orc help";
}
Hint explain(const string &m, const ErrorContext &e) {
  auto has = [&](const char *s) { return m.find(s) != string::npos; };
  const string id = e.id.empty() ? "ID" : clean(e.id, false);
  const string project = clean(e.project, false);
  const string op = clean(e.op, false);
  if (m.starts_with("unknown command: ")) {
    const string typo = m.substr(17);
    const string near = closest_command(typo);
    if (near.empty())
      return {"'" + clean(typo, false) + "' is not an orc command.", "orc help", "see"};
    return {"'" + clean(typo, false) + "' is not an orc command.", "orc " + near, "did you mean"};
  }
  if (has("this folder is not an Orc project"))
    return {"This folder is not an Orc project yet.", "orc init"};
  if (has("unknown project"))
    return {"The server does not know project " + project + ".", "orc init"};
  if (has("assignment not found"))
    return {"Job " + id + " not found in project " + project + ".", "orc log"};
  if (has("run not found")) {
    if (!e.run.empty())
      return {"Job " + id + " has no run " + clean(e.run, false) + ".", "orc runs " + id};
    return {"Job " + id + " has not started yet, so it has no output.", "orc output " + id + " --follow"};
  }
  if (m == "job has no branch")
    return {"Job " + id + " has not started, so it has no changes yet.", "orc show " + id};
  if (has("commit or stash your own changes first"))
    return {"You have uncommitted changes here. Nothing was merged.", "git stash   (or commit them, then merge again)"};
  if (has("merge stopped, nothing changed"))
    return {capitalize(clean(m, false)), "git merge BRANCH   (to resolve it by hand, see orc show " + id + " for the branch)"};
  if (has("not in review"))
    return {"Job " + id + " is not in review, so there is nothing to merge or close.", "orc show " + id};
  if (has("assignment is not blocked"))
    return {"Job " + id + " is not waiting for an answer.", "orc show " + id};
  if (has("run ended, send guidance and retry"))
    return {"Job " + id + " is blocked, but its run has ended, so it cannot continue.",
            "orc retry " + id};
  if (has("assignment is not active"))
    return {"Job " + id + " is not queued or running, so there is nothing to stop.", "orc show " + id};
  if (has("already active"))
    return {"Job " + id + " is still active.", "orc stop " + id + ", then retry once it has stopped"};
  if (m == "not logged in")
    return {"This computer is not logged in to a server.", "orc login USER@SERVER"};
  if (m == "not a Git repository")
    return {"This folder is not a Git repository.", "git init"};
  if (m == "no commit yet")
    return {"This repository has no commit yet, and jobs start from one.", "git add . && git commit -m \"First commit\""};
  if (has("name taken: "))
    return {"Another repository already uses the name " + clean(m.substr(m.find(": ") + 2), false) + ".",
            "orc init OTHER-NAME"};
  if (has("open in orc attach"))
    return {"Job " + id + " is open in orc attach. Leave that session first.", "orc show " + id};
  if (m == "no live run")
    return {"Job " + id + " has no live run to join.", "orc output " + id};
  if (m == "headless run")
    return {"Job " + id + " runs without a terminal, so there is nothing to attach to.", "orc output " + id + " --follow"};
  if (m == "not running")
    return {"Job " + id + " is not running, so it cannot be paused.", "orc show " + id};
  if (has("resume or stop before replacing"))
    return {"Job " + id + " is waiting for an answer, so its memo cannot be replaced.", "orc reply " + id + " \"answer\""};
  if (has("empty assignment"))
    return {"The prompt is empty.", "orc run \"describe the task\""};
  if (has("empty message"))
    return {"The message is empty.", "orc " + op + " " + id + " \"text\""};
  if (has("missing argument")) {
    auto *c = find_command(e.op);
    string args = c ? c->args : "";
    string what = args.find("PROMPT") != string::npos ? "a prompt"
                  : args.find("ID TEXT") != string::npos ? "a job ID and a message"
                  : args.find("TEXT") != string::npos ? "a message"
                  : args.find("ID") != string::npos ? "a job ID"
                  : "more arguments";
    return {"orc " + op + " needs " + what + ".", usage_of(e.op), "usage"};
  }
  if (has("unexpected argument") || has("missing value for") || has("expected one text argument") ||
      has("unexpected command") || has("invalid number"))
    return {capitalize(clean(m, false)), usage_of(e.op), "usage"};
  if (has("invalid base"))
    return {"Git does not know the commit " + clean(m.substr(m.find(": ") + 2), false) + ".", "orc help run"};
  if (has("SSH coordinator") || has("SSH request") || has("SSH response") || has("oversized SSH"))
    return {capitalize(clean(m, false)), "orc login   (shows your server, then check that ssh to it works)"};
  if (has("has ever joined")) {
    string s = m.substr(0, m.find(", see orc workers"));
    return {capitalize(clean(s, false)), "orc workers"};
  }
  if (m == "missing token")
    return {"orc " + op + " only works inside a job. To answer a job yourself, use orc reply.", "orc reply " + id + " \"text\""};
  if (has("agent access denied"))
    return {"Inside a job, orc can only read jobs and post messages (agent access denied).", "orc help reply"};
  if (has("cannot read Orc configuration"))
    return {"Cannot read this folder's Orc settings.", "run orc inside the Git checkout, or pass --project NAME"};
  if (has("unknown operation"))
    return {"The server does not understand '" + op + "'. It may run an older orc.", "orc doctor"};
  if (has("upgrade coordinator"))
    return {capitalize(clean(m, false)), "run orc login again"};
  return {capitalize(clean(m, false)), ""};
}

size_t edit_distance(const string &a, const string &b) {
  std::vector<std::vector<size_t>> d(a.size() + 1, std::vector<size_t>(b.size() + 1, 0));
  for (size_t i = 0; i <= a.size(); ++i)
    d[i][0] = i;
  for (size_t j = 0; j <= b.size(); ++j)
    d[0][j] = j;
  for (size_t i = 1; i <= a.size(); ++i)
    for (size_t j = 1; j <= b.size(); ++j) {
      size_t cost = a[i - 1] == b[j - 1] ? 0 : 1;
      d[i][j] = std::min({d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost});
      if (i > 1 && j > 1 && a[i - 1] == b[j - 2] && a[i - 2] == b[j - 1])
        d[i][j] = std::min(d[i][j], d[i - 2][j - 2] + 1);
    }
  return d[a.size()][b.size()];
}
} // namespace

Style detect_style(bool verbose) {
  Style s;
  s.verbose = verbose;
  s.tty = isatty(STDOUT_FILENO) == 1;
  s.color = s.tty && env("NO_COLOR").empty() && env("TERM") != "dumb";
  s.unicode = false;
  for (auto key : {"LC_ALL", "LC_CTYPE", "LANG"}) {
    string v = env(key);
    if (v.empty())
      continue;
    for (auto &c : v)
      c = char(std::tolower(static_cast<unsigned char>(c)));
    s.unicode = v.find("utf-8") != string::npos || v.find("utf8") != string::npos;
    break;
  }
  bool sized = false;
  if (s.tty) {
    winsize ws{};
    if (ioctl(STDOUT_FILENO, TIOCGWINSZ, &ws) == 0 && ws.ws_col > 0) {
      s.width = ws.ws_col;
      s.height = ws.ws_row > 0 ? ws.ws_row : 24;
      sized = true;
    } else
      s.width = 80;
  }
  if (!sized) {
    // Piped output keeps a fixed width so it is stable, unless COLUMNS says otherwise.
    auto columns = env("COLUMNS");
    int n = 0;
    auto [p, ec] = std::from_chars(columns.data(), columns.data() + columns.size(), n);
    if (!columns.empty() && ec == std::errc{} && p == columns.data() + columns.size())
      s.width = n;
  }
  s.width = std::clamp(s.width, 20, 1000);
  return s;
}

char32_t next_codepoint(std::string_view s, size_t &i) {
  auto c = static_cast<unsigned char>(s[i]);
  if (c < 0x80) {
    ++i;
    return c;
  }
  int n;
  char32_t cp;
  if ((c & 0xE0) == 0xC0) {
    n = 1;
    cp = c & 0x1F;
  } else if ((c & 0xF0) == 0xE0) {
    n = 2;
    cp = c & 0x0F;
  } else if ((c & 0xF8) == 0xF0) {
    n = 3;
    cp = c & 0x07;
  } else {
    ++i;
    return 0xFFFD;
  }
  if (s.size() - i <= size_t(n)) {
    ++i;
    return 0xFFFD;
  }
  for (int k = 1; k <= n; ++k) {
    auto b = static_cast<unsigned char>(s[i + k]);
    if ((b & 0xC0) != 0x80) {
      ++i;
      return 0xFFFD;
    }
    cp = (cp << 6) | (b & 0x3F);
  }
  const char32_t least = n == 1 ? 0x80 : n == 2 ? 0x800 : 0x10000;
  if (cp < least || cp > 0x10FFFF || (cp >= 0xD800 && cp <= 0xDFFF)) {
    ++i;
    return 0xFFFD;
  }
  i += size_t(n) + 1;
  return cp;
}

void put_utf8(string &out, char32_t cp) {
  if (cp < 0x80)
    out += char(cp);
  else if (cp < 0x800) {
    out += char(0xC0 | (cp >> 6));
    out += char(0x80 | (cp & 0x3F));
  } else if (cp < 0x10000) {
    out += char(0xE0 | (cp >> 12));
    out += char(0x80 | ((cp >> 6) & 0x3F));
    out += char(0x80 | (cp & 0x3F));
  } else {
    out += char(0xF0 | (cp >> 18));
    out += char(0x80 | ((cp >> 12) & 0x3F));
    out += char(0x80 | ((cp >> 6) & 0x3F));
    out += char(0x80 | (cp & 0x3F));
  }
}

int codepoint_width(char32_t c) {
  if (c < 0x20 || (c >= 0x7F && c < 0xA0))
    return 0;
  if (c < 0x300)
    return 1;
  if (within(zero_width, c))
    return 0;
  return within(wide, c) ? 2 : 1;
}

string clean(std::string_view s, bool multiline) {
  string out;
  out.reserve(s.size());
  size_t i = 0;
  while (i < s.size()) {
    auto c = static_cast<unsigned char>(s[i]);
    if (c == 0x1B) {
      i = skip_escape(s, i);
      continue;
    }
    if (c < 0x80) {
      ++i;
      if (c == '\n')
        out += multiline ? "\n" : " ";
      else if (c == '\t')
        out += multiline ? "    " : " ";
      else if (c == '\r')
        continue;
      else if (c < 0x20 || c == 0x7F) {
        out += '^';
        out += c == 0x7F ? '?' : char(c + 64);
      } else
        out += char(c);
      continue;
    }
    char32_t cp = next_codepoint(s, i);
    if (cp >= 0x80 && cp < 0xA0) {
      // C1 controls, including the single-byte forms of CSI and OSC.
      if (cp == 0x9B)
        i = skip_csi(s, i);
      else if (cp == 0x90 || cp == 0x98 || cp == 0x9D || cp == 0x9E || cp == 0x9F)
        i = skip_string(s, i);
      continue;
    }
    if (bidi_control(cp))
      continue;
    if (cp == 0x2028 || cp == 0x2029) {
      out += multiline ? "\n" : " ";
      continue;
    }
    put_utf8(out, cp);
  }
  return out;
}

int text_width(std::string_view s) {
  int w = 0;
  size_t i = 0;
  while (i < s.size())
    w += codepoint_width(next_codepoint(s, i));
  return w;
}

string fit(std::string_view s, int width, bool unicode) {
  if (width <= 0)
    return "";
  if (text_width(s) <= width)
    return string(s);
  const string dots = unicode ? "…" : "...";
  const int dw = unicode ? 1 : 3;
  if (width <= dw)
    return string(size_t(width), '.');
  string out;
  int w = 0;
  size_t i = 0;
  while (i < s.size()) {
    size_t start = i;
    int cw = codepoint_width(next_codepoint(s, i));
    if (w + cw > width - dw)
      break;
    out.append(s.substr(start, i - start));
    w += cw;
  }
  while (!out.empty() && out.back() == ' ')
    out.pop_back();
  return out + dots;
}

string pad(std::string_view s, int width) {
  return string(s) + string(size_t(std::max(0, width - text_width(s))), ' ');
}

std::vector<string> wrap(std::string_view text, int width) {
  width = std::max(width, 8);
  std::vector<string> out;
  size_t pos = 0;
  for (;;) {
    const size_t nl = text.find('\n', pos);
    std::string_view line = text.substr(pos, nl == std::string_view::npos ? std::string_view::npos : nl - pos);
    size_t i = 0;
    while (i < line.size() && line[i] == ' ')
      ++i;
    const string indent(line.substr(0, std::min<size_t>(i, size_t(width / 2))));
    string cur = indent;
    int cw = int(indent.size());
    bool fresh = true;
    while (i < line.size()) {
      size_t j = line.find(' ', i);
      if (j == std::string_view::npos)
        j = line.size();
      std::string_view word = line.substr(i, j - i);
      i = j;
      while (i < line.size() && line[i] == ' ')
        ++i;
      if (word.empty())
        continue;
      int ww = text_width(word);
      if (!fresh && cw + 1 + ww > width) {
        out.push_back(cur);
        cur = indent;
        cw = int(indent.size());
        fresh = true;
      }
      while (cw + ww > width) {
        size_t n = cut_at(word, width - cw);
        out.push_back(cur + string(word.substr(0, n)));
        cur = indent;
        cw = int(indent.size());
        word.remove_prefix(n);
        ww = text_width(word);
      }
      if (word.empty())
        continue;
      if (!fresh) {
        cur += ' ';
        ++cw;
      }
      cur += string(word);
      cw += ww;
      fresh = false;
    }
    while (!cur.empty() && cur.back() == ' ')
      cur.pop_back();
    out.push_back(cur);
    if (nl == std::string_view::npos)
      break;
    pos = nl + 1;
  }
  return out;
}

string first_line(const string &text) {
  for (const auto &raw : split(clean(text, true), '\n')) {
    string line;
    bool space = false;
    for (char c : raw) {
      if (c == ' ') {
        space = !line.empty();
        continue;
      }
      if (space)
        line += ' ';
      space = false;
      line += c;
    }
    if (!line.empty())
      return line;
  }
  return "";
}

string title_of(const string &prompt, bool unicode) {
  string line = headline(prompt);
  if (line.empty())
    return "(empty prompt)";
  if (nonblank_lines(prompt) > 1)
    line += unicode ? " …" : " ...";
  return line;
}

string paint(const Style &st, std::string_view sgr, std::string_view text) {
  if (!st.color || sgr.empty() || text.empty())
    return string(text);
  return "\x1b[" + string(sgr) + "m" + string(text) + "\x1b[0m";
}

long now_seconds() {
  return long(std::chrono::duration_cast<std::chrono::seconds>(
                  std::chrono::system_clock::now().time_since_epoch())
                  .count());
}

string ago(const string &t, long now) {
  const long v = to_long(t);
  if (v <= 0)
    return "";
  const long d = now - v;
  if (d >= 86400L * 30) {
    std::time_t when = std::time_t(v);
    std::tm local{};
    localtime_r(&when, &local);
    char buf[16];
    std::strftime(buf, sizeof buf, "%Y-%m-%d", &local);
    return buf;
  }
  return ago_seconds(d);
}

string span(long s) {
  if (s < 0)
    s = 0;
  if (s < 60)
    return to_string(s) + "s";
  if (s < 3600)
    return to_string(s / 60) + "m" + (s % 60 ? " " + to_string(s % 60) + "s" : string());
  if (s < 86400)
    return to_string(s / 3600) + "h" + (s % 3600 / 60 ? " " + to_string(s % 3600 / 60) + "m" : string());
  return to_string(s / 86400) + "d" + (s % 86400 / 3600 ? " " + to_string(s % 86400 / 3600) + "h" : string());
}

const std::vector<Command> &commands() {
  static const std::vector<Command> list = {
      {"login", "Set up", "[USER@SERVER]", "Use a server, once per computer", "orc login [USER@SERVER]",
       "Needs SSH to it without a password. Installs or updates orc there, so repeat it after an upgrade.\n"
       "On its own it shows the server. Without one, jobs run on this computer.",
       "orc login ubuntu@192.0.2.1"},
      {"init", "Set up", "[NAME]", "Use orc in this Git repository, once per project",
       "orc init [NAME] [--laptop] [--local]",
       "NAME is the folder's name unless you give one.\n"
       "  --laptop   run jobs on this computer too, not only on the server\n"
       "  --local    do not use the server",
       "orc init"},
      {"chat", "Start", "", "Open a persistent agent terminal",
       "orc chat [--agent NAME] [--model NAME] [--machine NAME] [--base COMMIT] [--request-id KEY]",
       "Starts on a worker with --chats. Detach with Ctrl-b d, return with orc attach ID.\n"
       "Exit the agent to save work normally. orc close ID interrupts a live chat. --json only queues.",
       "orc chat --agent claude --model opus --machine laptop"},
      {"run", "Start", "PROMPT", "Give an agent a job, in its own worktree and branch",
       "orc run [--agent NAME] [--model NAME] [--machine NAME] [--base COMMIT]\n"
       "        [--requires TAG,TAG] [--request-id KEY] [--private] PROMPT",
       "Uncommitted changes are not included. Put a prompt that starts with a dash after --.\n"
       "  --agent NAME       claude, codex, opencode or any agent a worker offers\n"
       "  --model NAME       a model by the agent's own name for it, for example opus.\n"
       "                     Without it the agent picks its default\n"
       "  --machine NAME     run on that machine, for example oracle or laptop\n"
       "  --base COMMIT      start from another commit or branch, not your current one\n"
       "  --requires TAGS    every tag must match the worker, for example gpu,cuda\n"
       "  --request-id KEY   repeat a lost submission safely with the same key\n"
       "  --private          hide the job from other jobs' mailboxes",
       "orc run --agent claude \"Add tests for the parser\""},
      {"stop", "Start", "ID", "Stop a queued or running job", "orc stop ID", "", "orc stop 12"},
      {"retry", "Start", "ID", "Run a finished, failed or stopped job again", "orc retry ID",
       "Starts a new attempt with the same prompt, base policy and thread. It can use model usage again.",
       "orc retry 12"},
      {"status", "Look", "", "What needs you, what is running, free machines", "orc status [--verbose]",
       "Running orc on its own in a project shows the same summary.", "orc status"},
      {"inbox", "Look", "[--limit N]", "Reports from agents, what needs you first", "orc inbox [--limit N] [--all]",
       "Blocked questions come first, then jobs ready for review, then recent memos.\n"
       "  --all   every project in this database",
       "orc inbox"},
      {"log", "Look", "[--limit N]", "All jobs, newest first", "orc log [--limit N]",
       "A terminal shows the newest 20. Piped output and --json list every job unless --limit is given.",
       "orc log --limit 50"},
      {"show", "Look", "ID", "Read one job: its report and what to do next", "orc show ID [--prompt] [--verbose]",
       "  --prompt    print the whole prompt\n"
       "  --verbose   include sessions, commits and internal fields",
       "orc show 12"},
      {"diff", "Look", "ID", "What the job changed", "orc diff ID [--stat]",
       "Compares the job's branch with the commit it started from. Gets the branch from the server if needed.\n"
       "  --stat   only the files and how much changed",
       "orc diff 12"},
      {"output", "Look", "ID", "What the agent printed", "orc output ID [--follow] [--raw] [--run RUN] [--tail BYTES]",
       "On a terminal, screen redraws and spinners are replayed into a readable transcript.\n"
       "Piped output is the exact bytes, as before.\n"
       "  --follow, -f   keep printing until the run ends\n"
       "  --raw          exact bytes, including terminal control sequences\n"
       "  --run RUN      an earlier attempt, see orc runs ID\n"
       "  --tail BYTES   only the last BYTES bytes, 1 to 1048576",
       "orc output 12 --follow"},
      {"watch", "Look", "ID", "Watch an agent live without touching it", "orc watch ID",
       "Follows what the agent says and runs.", "orc watch 12"},
      {"attach", "Look", "ID", "Take over an agent's conversation", "orc attach ID [--yes]",
       "Stops the run if it is still going, reopens its conversation with its files and saves your\n"
       "changes to the job's branch when you leave. Works the same on the server and on this computer.\n"
       "Chats and --interactive runs open live. Leave it running with Ctrl-b then d.\n"
       "  --yes   stop a running job without asking",
       "orc attach 12"},
      {"reply", "Decide", "ID TEXT", "Answer an agent that is waiting for you", "orc reply ID TEXT",
       "If the job is not waiting, this only saves a note on it. The agent is not told.\n"
       "Inside a job, \"$ORC_BIN\" reply TEXT posts to the job's own thread.",
       "orc reply 12 \"Yes, keep the public API\""},
      {"merge", "Decide", "ID", "Merge the job into your current branch and close it", "orc merge ID",
       "Your checkout must have no uncommitted changes. If there is a conflict, nothing changes.\n"
       "It does not push.",
       "orc merge 12"},
      {"close", "Decide", "ID [TEXT]", "Finish with a job without merging it", "orc close ID [TEXT]",
       "The branch stays, and for review TEXT is saved. Clears a failed or lost job from the inbox too.\n"
       "For a live chat this interrupts the agent.", "orc close 12 \"Solved differently\""},
      {"thread", "More", "ID", "Messages between you and a job", "orc thread ID [--limit N]",
       "With --limit, the newest N messages, oldest first.", "orc thread 12"},
      {"runs", "More", "ID", "Every attempt of a job", "orc runs ID [--verbose]",
       "--verbose adds each attempt's branch and commit.", "orc runs 12"},
      {"events", "More", "ID", "State changes of a job", "orc events ID", "", "orc events 12"},
      {"block", "More", "ID TEXT", "Pause a running job with a note", "orc block ID TEXT",
       "Inside a job, orc block TEXT asks the human and waits for orc reply.",
       "orc block 12 \"Hold off on the database change\""},
      {"workers", "More", "", "Machines, free slots and last heartbeat", "orc workers [--verbose]", "",
       "orc workers"},
      {"doctor", "More", "", "Check database, disk and build compatibility", "orc doctor [--verbose]", "",
       "orc doctor"},
      {"context", "More", "", "Which project and server this folder uses", "orc context",
       "Works offline.", "orc context"},
      {"version", "More", "", "Version of this orc", "orc version [--verbose]", "", "orc version"},
      {"capabilities", "More", "", "What the server supports", "orc capabilities", "", "orc capabilities"},
      {"worker", "Services", "-- PROGRAM", "Run jobs on this machine, usually as a service",
       "orc worker [--name NAME] [--agent NAMES] [--tags TAGS] [--concurrency N] [--once]\n"
       "          [--interactive] [--chats] [--host SSH_ALIAS] [--drain] [--push] [--timeout SECONDS]\n"
       "          [--log-bytes N] [--machine-slots N] [--gpu-slots N]\n"
       "          [--connect USER@SERVER] [--auto-merge --check PROGRAM] -- PROGRAM ARGS...",
       "An argument that is exactly {prompt} becomes the job's prompt.\n"
       "  --chats   accept persistent chats too. The program must support ORC_CHAT=1.",
       "orc worker --name laptop --agent sim -- python3 experiment.py {prompt}"},
      {"serve", "Services", "", "Server end of an SSH connection",
       "orc serve [--worker NAME | --mailbox] [--project NAME]",
       "orc uses it over SSH. Reads one JSON request per line.", "orc serve --mailbox --project my-app"},
      {"memo", "Inside a job", "TEXT", "Save this job's current summary for the human", "orc memo [ID] TEXT",
       "The memo is what the human reads in orc inbox and orc show.", "\"$ORC_BIN\" memo \"Done: tests pass\""},
  };
  return list;
}

const Command *find_command(const string &word) {
  // Names the protocol and older scripts use. They work, but help shows one name each.
  static const std::map<string, string> older{{"assign", "run"},  {"list", "log"},     {"logs", "output"},
                                              {"send", "reply"},  {"resume", "reply"}, {"resolve", "close"}};
  const auto it = older.find(word);
  const string &name = it == older.end() ? word : it->second;
  for (const auto &c : commands())
    if (name == c.name)
      return &c;
  return nullptr;
}

string closest_command(const string &typo) {
  if (typo.empty() || typo.size() > 40)
    return "";
  std::vector<string> names{"help"};
  for (const auto &c : commands())
    names.push_back(c.name);
  for (const auto &n : names)
    if (typo.size() >= 2 && n.starts_with(typo))
      return n;
  string best;
  size_t best_d = 3;
  for (const auto &n : names) {
    size_t d = edit_distance(typo, n);
    if (d < best_d && d < n.size()) {
      best_d = d;
      best = n;
    }
  }
  return best;
}

void print_help(std::ostream &out, const Style &st, const string &topic, bool all) {
  if (!topic.empty()) {
    auto *c = find_command(topic);
    require(c != nullptr, "unknown command: " + topic);
    out << paint(st, "1", c->usage) << "\n\n" << c->summary << ".\n";
    if (*c->details)
      out << c->details << '\n';
    out << '\n' << paint(st, "1", "Example") << "\n  " << c->example << '\n';
    return;
  }
  auto say = [&](const char *text) {
    for (auto &line : wrap(text, st.width))
      out << line << '\n';
  };
  say("orc hands work to coding agents. Each gets its own worktree and branch, and reports back. You read, "
      "question and merge.");
  std::vector<const char *> groups{"Set up", "Start", "Look", "Decide"};
  if (all)
    groups.insert(groups.end(), {"More", "Services", "Inside a job"});
  for (const char *g : groups) {
    out << '\n' << paint(st, "1", g) << '\n';
    const int room = st.width - 24;
    for (const auto &c : commands()) {
      if (string(c.group) != g)
        continue;
      const string left = string(c.name) + (*c.args ? string(" ") + c.args : string());
      out << "  " << pad(left, 20) << "  " << (room >= 16 ? fit(c.summary, room, st.unicode) : string(c.summary)) << '\n';
    }
    if (string(g) == "Inside a job") {
      out << "  " << pad("block TEXT", 20) << "  Ask the human and wait for the answer\n";
      out << "  " << pad("reply TEXT", 20) << "  Post to this job's thread\n";
    }
  }
  out << '\n';
  if (all)
    say("Options: --json  --project NAME  --local  --verbose");
  say(all ? "orc help COMMAND explains one command."
          : "orc help COMMAND explains one command. orc help --all lists setup and maintenance too.");
}

ErrorContext &error_context() {
  static ErrorContext context;
  return context;
}

string error_text(const string &message) {
  if (error_context().raw)
    return "orc: " + message + "\n";
  const bool color = isatty(STDERR_FILENO) == 1 && env("NO_COLOR").empty() && env("TERM") != "dumb";
  const Hint h = explain(message, error_context());
  string out = (color ? string("\x1b[1;31morc:\x1b[0m ") : string("orc: ")) + h.sentence + "\n";
  if (!h.fix.empty())
    out += "  " + h.label + ": " + h.fix + "\n";
  return out;
}

void render(std::ostream &out, const Style &st, const View &v, const Rows &rows) {
  const string &op = v.op;
  if (op == "list")
    render_list(out, st, v, rows);
  else if (op == "inbox")
    render_inbox(out, st, v, rows);
  else if (op == "show")
    render_show(out, st, v, rows);
  else if (op == "thread")
    render_thread(out, st, v, rows);
  else if (op == "status" || op == "doctor")
    render_status(out, st, v, rows);
  else if (op == "workers")
    render_workers(out, st, v, rows);
  else if (op == "runs")
    render_runs(out, st, v, rows);
  else if (op == "events")
    render_events(out, st, rows);
  else if (op == "context") {
    const Row info = rows.empty() ? Row{} : rows.front();
    out << paint(st, "2", "Project      ") << clean(get(info, "project"), false) << '\n'
        << paint(st, "2", "Server       ") << (get(info, "coordinator") == "local" ? "this computer" : clean(get(info, "coordinator"), false)) << '\n';
  } else if (op == "capabilities")
    render_pairs(out, st, rows);
  else
    render_ack(out, st, v, rows);
}

void render_version(std::ostream &out, const Style &st) {
  out << "orc " << ORC_VERSION << '\n';
  if (st.verbose) {
    const Row info = build_info();
    for (const auto &[k, val] : info)
      if (k != "version")
        out << paint(st, "2", pad(k, 9)) << "  " << val << '\n';
  }
}

void render_intro(std::ostream &out, const Style &st) {
  out << "This folder is not an Orc project.\n"
      << "  " << pad("Make it one:", 16) << "orc init\n"
      << "  " << pad("Use another:", 16) << "orc status --project NAME\n\n";
  print_help(out, st, "");
}

// Replay ----------------------------------------------------------------------

Replay::Replay(int width, int height) : W(std::max(width, 20)), H(std::max(height, 2)) {
  grid.assign(size_t(H), blank());
  bottom = H - 1;
}

Replay::Line Replay::blank() const { return Line{Cells(size_t(W), string(" ")), false}; }

void Replay::feed(std::string_view bytes) {
  string joined = cut + string(bytes);
  cut.clear();
  // A read can end inside a character. Keep its first bytes for the next one.
  for (size_t back = 1; back <= std::min<size_t>(3, joined.size()); ++back) {
    auto b = static_cast<unsigned char>(joined[joined.size() - back]);
    if ((b & 0xC0) == 0x80)
      continue;
    if (size_t(b >= 0xF0 ? 4 : b >= 0xE0 ? 3 : b >= 0xC0 ? 2 : 1) > back) {
      cut = joined.substr(joined.size() - back);
      joined.resize(joined.size() - back);
    }
    break;
  }
  for (size_t i = 0; i < joined.size();)
    codepoint(next_codepoint(joined, i));
}

void Replay::codepoint(char32_t c) {
  switch (state) {
  case State::Text:
    if (c == 0x1B) {
      state = State::Esc;
      controls = true;
    } else if (c < 0x20 || c == 0x7F)
      control(c);
    else if (c >= 0x80 && c < 0xA0) {
      if (c == 0x9B) {
        state = State::Csi;
        params.clear();
        intermediate = false;
      } else if (c == 0x90 || c == 0x98 || c == 0x9D || c == 0x9E || c == 0x9F)
        state = State::Str;
      controls = true;
    } else
      print(c);
    return;
  case State::Esc:
    state = State::Text;
    if (c == '[') {
      state = State::Csi;
      params.clear();
      intermediate = false;
    } else if (c == ']' || c == 'P' || c == 'X' || c == '^' || c == '_')
      state = State::Str;
    else if (c >= 0x20 && c <= 0x2F)
      state = State::EscInter;
    else if (c == 0x1B)
      state = State::Esc;
    else if (c < 0x20) {
      control(c);
      state = State::Esc;
    } else
      escape(c);
    return;
  case State::EscInter:
    if (c < 0x20)
      control(c);
    else if (c > 0x2F)
      state = State::Text;
    return;
  case State::Csi:
    if (c >= 0x30 && c <= 0x3F) {
      if (params.size() < 64)
        params += char(c);
    } else if (c >= 0x20 && c <= 0x2F)
      intermediate = true;
    else if (c >= 0x40 && c <= 0x7E) {
      state = State::Text;
      csi(char(c));
    } else if (c == 0x1B)
      state = State::Esc;
    else if (c < 0x20)
      control(c);
    else
      state = State::Text;
    return;
  case State::Str:
    if (c == 0x07 || c == 0x9C)
      state = State::Text;
    else if (c == 0x1B)
      state = State::StrEsc;
    return;
  case State::StrEsc:
    if (c == '\\')
      state = State::Text;
    else {
      state = State::Esc;
      codepoint(c);
    }
    return;
  }
}

void Replay::control(char32_t c) {
  switch (c) {
  case '\n':
  case 0x0B:
  case 0x0C:
    newline();
    break;
  case '\r':
    x = 0;
    pending = false;
    break;
  case '\b':
    if (x > 0)
      --x;
    pending = false;
    break;
  case '\t':
    x = std::min(W - 1, (x / 8 + 1) * 8);
    pending = false;
    break;
  default:
    break;
  }
}

void Replay::print(char32_t c) {
  if (bidi_control(c))
    return;
  const int w = codepoint_width(c);
  string glyph;
  put_utf8(glyph, c);
  if (w == 0) {
    int at = pending ? x : x - 1;
    if (at >= 0) {
      auto &row = grid[size_t(y)].cells;
      if (row[size_t(at)].empty() && at > 0)
        --at;
      row[size_t(at)] += glyph;
    }
    return;
  }
  if (pending && autowrap) {
    grid[size_t(y)].wrapped = true;
    x = 0;
    linefeed();
  }
  pending = false;
  if (w == 2 && x == W - 1) {
    if (!autowrap)
      return;
    grid[size_t(y)].cells[size_t(x)] = " ";
    grid[size_t(y)].wrapped = true;
    x = 0;
    linefeed();
  }
  auto &row = grid[size_t(y)].cells;
  if (row[size_t(x)].empty() && x > 0)
    row[size_t(x - 1)] = " ";
  if (x + w < W && row[size_t(x + w)].empty())
    row[size_t(x + w)] = " ";
  row[size_t(x)] = glyph;
  if (w == 2)
    row[size_t(x + 1)].clear();
  if (x + w >= W) {
    x = W - 1;
    pending = true;
  } else
    x += w;
}

void Replay::escape(char32_t c) {
  pending = false;
  switch (c) {
  case '7':
    saved_x = x;
    saved_y = y;
    break;
  case '8':
    x = saved_x;
    y = saved_y;
    break;
  case 'D':
    linefeed();
    break;
  case 'E':
    newline();
    break;
  case 'M':
    if (y == top)
      scroll_down(1);
    else if (y > 0)
      --y;
    break;
  case 'c':
    if (alt)
      leave_alt();
    top = 0;
    bottom = H - 1;
    autowrap = true;
    x = y = 0;
    clear();
    break;
  default:
    break;
  }
}

void Replay::csi(char final) {
  controls = true;
  std::string_view ps = params;
  char priv = 0;
  if (!ps.empty() && ps.front() >= 0x3C && ps.front() <= 0x3F) {
    priv = ps.front();
    ps.remove_prefix(1);
  }
  std::vector<int> a;
  int cur = -1;
  for (char ch : ps) {
    if (ch >= '0' && ch <= '9')
      cur = std::min(100000, (cur < 0 ? 0 : cur) * 10 + (ch - '0'));
    else if (ch == ';' || ch == ':') {
      a.push_back(cur);
      cur = -1;
    }
  }
  a.push_back(cur);
  auto arg = [&](size_t i, int fallback) { return i < a.size() && a[i] > 0 ? a[i] : fallback; };
  if (priv == '?') {
    if (final == 'h' || final == 'l')
      for (int m : a)
        mode(m, final == 'h');
    return;
  }
  if (priv || intermediate || final == 'm')
    return;
  pending = false;
  switch (final) {
  case 'A':
    y = std::max(y >= top ? top : 0, y - arg(0, 1));
    break;
  case 'B':
  case 'e':
    y = std::min(y <= bottom ? bottom : H - 1, y + arg(0, 1));
    break;
  case 'C':
  case 'a':
    x = std::min(W - 1, x + arg(0, 1));
    break;
  case 'D':
    x = std::max(0, x - arg(0, 1));
    break;
  case 'E':
    y = std::min(y <= bottom ? bottom : H - 1, y + arg(0, 1));
    x = 0;
    break;
  case 'F':
    y = std::max(y >= top ? top : 0, y - arg(0, 1));
    x = 0;
    break;
  case 'G':
  case '`':
    x = std::clamp(arg(0, 1) - 1, 0, W - 1);
    break;
  case 'd':
    y = std::clamp(arg(0, 1) - 1, 0, H - 1);
    break;
  case 'H':
  case 'f':
    y = std::clamp(arg(0, 1) - 1, 0, H - 1);
    x = std::clamp(arg(1, 1) - 1, 0, W - 1);
    break;
  case 'J':
    erase_display(arg(0, 0));
    break;
  case 'K':
    erase_line(arg(0, 0));
    break;
  case 'L':
  case 'M':
    if (y >= top && y <= bottom) {
      const int n = std::min(arg(0, 1), bottom - y + 1);
      for (int k = 0; k < n; ++k) {
        if (final == 'L') {
          grid.erase(grid.begin() + bottom);
          grid.insert(grid.begin() + y, blank());
        } else {
          grid.erase(grid.begin() + y);
          grid.insert(grid.begin() + bottom, blank());
        }
      }
      x = 0;
    }
    break;
  case 'P':
  case '@':
  case 'X': {
    auto &row = grid[size_t(y)].cells;
    const int n = std::min(arg(0, 1), W - x);
    if (final == 'P') {
      row.erase(row.begin() + x, row.begin() + x + n);
      row.insert(row.end(), size_t(n), string(" "));
    } else if (final == '@') {
      row.insert(row.begin() + x, size_t(n), string(" "));
      row.resize(size_t(W));
    } else
      std::fill(row.begin() + x, row.begin() + x + n, string(" "));
    // Never leave half of a wide character behind.
    for (size_t i = 0; i < row.size(); ++i)
      if (row[i].empty() && (i == 0 || row[i - 1].empty() || row[i - 1] == " "))
        row[i] = " ";
    break;
  }
  case 'S':
    scroll_up(arg(0, 1));
    break;
  case 'T':
    if (a.size() <= 1)
      scroll_down(arg(0, 1));
    break;
  case 'r': {
    const int t = arg(0, 1) - 1, b = std::min(arg(1, H), H) - 1;
    if (t < b) {
      top = t;
      bottom = b;
    }
    x = 0;
    y = 0;
    break;
  }
  case 's':
    if (a.size() == 1 && a[0] < 0) {
      saved_x = x;
      saved_y = y;
    }
    break;
  case 'u':
    x = saved_x;
    y = saved_y;
    break;
  default:
    break;
  }
}

void Replay::mode(int m, bool on) {
  if (m == 7)
    autowrap = on;
  else if (m == 47 || m == 1047 || m == 1049) {
    if (on)
      enter_alt();
    else
      leave_alt();
  } else if (m == 1048) {
    if (on) {
      saved_x = x;
      saved_y = y;
    } else {
      x = saved_x;
      y = saved_y;
    }
  }
}

void Replay::linefeed() {
  pending = false;
  if (y == bottom)
    scroll_up(1);
  else if (y < H - 1)
    ++y;
}

void Replay::newline() {
  // Recordings of plain pipes have no carriage returns, so a line feed also
  // returns to the first column, as with the terminal's newline mode.
  grid[size_t(y)].wrapped = false;
  x = 0;
  linefeed();
}

void Replay::scroll_up(int n) {
  n = std::min(n, bottom - top + 1);
  for (int k = 0; k < n; ++k) {
    if (!alt && top == 0)
      commit(grid[size_t(top)]);
    grid.erase(grid.begin() + top);
    grid.insert(grid.begin() + bottom, blank());
  }
}

void Replay::scroll_down(int n) {
  n = std::min(n, bottom - top + 1);
  for (int k = 0; k < n; ++k) {
    grid.erase(grid.begin() + bottom);
    grid.insert(grid.begin() + top, blank());
  }
}

void Replay::erase_line(int m) {
  auto &row = grid[size_t(y)].cells;
  const int from = m == 0 ? x : 0, to = m == 1 ? x : W - 1;
  if (from > 0 && row[size_t(from)].empty())
    row[size_t(from - 1)] = " ";
  if (to + 1 < W && row[size_t(to + 1)].empty())
    row[size_t(to + 1)] = " ";
  for (int i = from; i <= to; ++i)
    row[size_t(i)] = " ";
  if (m != 1)
    grid[size_t(y)].wrapped = false;
}

void Replay::erase_display(int m) {
  if (m == 3)
    return; // scrollback: nothing to do, the transcript keeps it
  if (m == 2 || (m == 0 && x == 0 && y == 0)) {
    clear();
    return;
  }
  if (m == 0) {
    erase_line(0);
    for (int r = y + 1; r < H; ++r)
      grid[size_t(r)] = blank();
  } else if (m == 1) {
    erase_line(1);
    for (int r = 0; r < y; ++r)
      grid[size_t(r)] = blank();
  }
}

// A cleared screen is usually redrawn from the start of the program's output
// (Ink, which Claude Code uses, reprints everything). What is printed next is
// compared with the transcript, and a repeat of it is dropped.
void Replay::clear() {
  grid.assign(size_t(H), blank());
  if (alt)
    return;
  if (!partial.empty()) {
    emit(partial);
    partial.clear();
  }
  settle();
  replay = true;
}

void Replay::enter_alt() {
  if (alt)
    return;
  // Rows above the cursor come before the full-screen view in the transcript.
  for (int r = 0; r < y; ++r)
    commit(grid[size_t(r)]);
  grid.erase(grid.begin(), grid.begin() + y);
  grid.resize(size_t(H), blank());
  main_grid = grid;
  main_x = x;
  main_y = 0;
  grid.assign(size_t(H), blank());
  alt = true;
  pending = false;
}

void Replay::leave_alt() {
  if (!alt)
    return;
  alt = false;
  commit_rows(grid); // keep the last full-screen view in the transcript
  grid = main_grid;
  x = main_x;
  y = main_y;
  top = 0;
  bottom = H - 1;
  pending = false;
}

void Replay::commit_rows(const std::vector<Line> &rows) {
  int last = int(rows.size()) - 1;
  while (last >= 0 && !rows[size_t(last)].wrapped && text(rows[size_t(last)], true).empty())
    --last;
  for (int r = 0; r <= last; ++r) {
    Line l = rows[size_t(r)];
    if (r == last)
      l.wrapped = false;
    commit(l);
  }
}

void Replay::commit(const Line &l) {
  if (l.wrapped) {
    partial += text(l, false);
    return;
  }
  string s = partial + text(l, true);
  partial.clear();
  emit(std::move(s));
}

void Replay::emit(string line) {
  while (!line.empty() && line.back() == ' ')
    line.pop_back();
  if (!replay) {
    history.push_back(std::move(line));
    return;
  }
  if (held.empty()) {
    if (line.empty()) {
      history.push_back(std::move(line));
      return;
    }
    starts.clear();
    const size_t from = history.size() > 50000 ? history.size() - 50000 : 0;
    for (size_t i = from; i < history.size(); ++i)
      if (history[i] == line)
        starts.push_back(i);
    if (starts.empty()) {
      replay = false;
      history.push_back(std::move(line));
      return;
    }
    held.push_back(std::move(line));
    return;
  }
  std::vector<size_t> next;
  for (size_t s : starts)
    if (s + held.size() < history.size() && history[s + held.size()] == line)
      next.push_back(s);
  if (!next.empty()) {
    starts = std::move(next);
    held.push_back(std::move(line));
    return;
  }
  settle();
  history.push_back(std::move(line));
}

void Replay::settle() {
  // Two or more lines in a row that match the transcript are a redraw.
  // A single matching line is more likely genuine output.
  if (held.size() == 1)
    history.push_back(held.front());
  held.clear();
  starts.clear();
  replay = false;
}

string Replay::text(const Line &l, bool trim) const {
  string s;
  for (const auto &c : l.cells)
    s += c;
  if (trim)
    while (!s.empty() && s.back() == ' ')
      s.pop_back();
  return s;
}

std::vector<string> Replay::take() {
  std::vector<string> out(history.begin() + long(taken), history.end());
  taken = history.size();
  return out;
}

std::vector<string> Replay::visible() const {
  std::vector<string> out;
  string cur = partial;
  for (const auto &l : grid) {
    cur += text(l, !l.wrapped);
    if (!l.wrapped) {
      out.push_back(cur);
      cur.clear();
    }
  }
  if (!cur.empty())
    out.push_back(cur);
  while (!out.empty() && out.back().empty())
    out.pop_back();
  return out;
}

std::vector<string> Replay::finish() {
  if (alt) {
    const auto shown = grid;
    alt = false;
    grid = main_grid;
    commit_rows(grid);
    commit_rows(shown);
  } else
    commit_rows(grid);
  if (!partial.empty()) {
    emit(partial);
    partial.clear();
  }
  settle();
  grid.assign(size_t(H), blank());
  x = y = 0;
  return take();
}

std::vector<string> Tidy::push(const string &line) {
  std::vector<string> out;
  if (line.find_first_not_of(' ') == string::npos) {
    out = flush();
    if (started)
      blank = true;
    last.clear();
    return out;
  }
  if (line == last) {
    ++repeats;
    return out;
  }
  out = flush();
  if (blank)
    out.push_back("");
  out.push_back(line);
  last = line;
  started = true;
  blank = false;
  return out;
}

std::vector<string> Tidy::flush() {
  std::vector<string> out;
  if (repeats == 1)
    out.push_back(last);
  else if (repeats > 1)
    out.push_back(paint(st, "2", "  (same line " + to_string(repeats) + " more times)"));
  repeats = 0;
  return out;
}

void print_transcript(std::ostream &out, const Style &st, Replay &screen, const string &id) {
  Tidy tidy(st);
  bool any = false;
  auto put = [&](const std::vector<string> &lines) {
    for (const auto &l : lines) {
      out << l << '\n';
      any = true;
    }
  };
  for (const auto &l : screen.finish())
    put(tidy.push(clean(l, false)));
  put(tidy.flush());
  if (!any)
    out << paint(st, "2", "No output yet.") << '\n';
  else if (screen.redrawn())
    out << paint(st, "2", "(Screen redraws replayed as text. Exact bytes: orc output " + clean(id, false) + " --raw)")
        << '\n';
}

void follow_logs(const Client &c, const Style &st, Row p, bool raw) {
  const string id = p.at("id");
  const bool pinned = !p["run"].empty();
  bool told = false;
  for (;;) {
    auto task = c.ask("show", {{"id", id}});
    require(!task.empty(), "assignment not found");
    if (!pinned)
      p["run"] = get(task.front(), "run");
    if (!p["run"].empty())
      break;
    const string status = get(task.front(), "status");
    require(status == "queued" || status == "running" || status == "blocked" || status == "stopping",
            "job " + id + " ended (" + status + ") before it started a run");
    if (!told) {
      std::cerr << "Waiting for job " << id << " to start. Press Ctrl-C to stop watching.\n";
      told = true;
    }
    std::this_thread::sleep_for(2s);
  }
  const string run = p["run"];
  string after = "0";
  Replay screen;
  Tidy tidy(st);
  int live = 0;
  bool ended = false;
  auto put = [&](const std::vector<string> &lines) {
    for (const auto &l : lines)
      std::cout << l << '\n';
  };
  for (int passes = 0; passes < 2;) {
    for (;;) {
      auto rows = c.ask("logs", {{"id", id}, {"run", run}, {"after", after}});
      for (const auto &r : rows) {
        const auto bytes = decode(r.at("chunk"));
        if (raw)
          std::cout << bytes;
        else
          screen.feed(bytes);
        after = r.at("id");
      }
      if (rows.size() < 32)
        break;
    }
    if (!ended) {
      auto task = c.ask("show", {{"id", id}});
      ended = task.empty() || get(task.front(), "run") != run || get(task.front(), "run_status") != "running";
    }
    // After the run ends, read once more for output uploaded at the last moment.
    if (ended)
      ++passes;
    if (!raw) {
      if (live) {
        std::cout << "\x1b[" << live << "F\x1b[J";
        live = 0;
      }
      for (const auto &l : screen.take())
        put(tidy.push(clean(l, false)));
      if (!ended) {
        const auto rows = screen.visible();
        const size_t room = size_t(std::max(1, std::min(st.height - 2, 15)));
        for (size_t i = rows.size() > room ? rows.size() - room : 0; i < rows.size(); ++i) {
          std::cout << fit(clean(rows[i], false), st.width - 1, st.unicode) << '\n';
          ++live;
        }
      }
    }
    std::cout.flush();
    if (!ended)
      std::this_thread::sleep_for(1s);
  }
  if (!raw) {
    for (const auto &l : screen.finish())
      put(tidy.push(clean(l, false)));
    put(tidy.flush());
    auto task = c.ask("show", {{"id", id}});
    const string status = task.empty() ? "" : clean(get(task.front(), "status"), false);
    std::cout << paint(st, "2", "Run ended" + (status.empty() ? string() : ", job " + id + " is " + status) +
                                    ". Details: orc show " + id)
              << '\n';
  }
  std::cout.flush();
}
} // namespace orc
