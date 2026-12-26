#pragma once
// Everything a person reads. --json output never passes through this file.
#include "orc.hpp"
#include <string_view>

namespace orc {
struct Style {
  bool tty = false;     // stdout is a terminal
  bool color = false;   // tty, NO_COLOR unset and TERM is not dumb
  bool unicode = true;  // the locale is UTF-8, so … and · are safe
  bool verbose = false; // --verbose: show hashes, sessions and internal fields
  int width = 100;      // columns; piped output uses a fixed width
  int height = 24;
};
Style detect_style(bool verbose);

// Text. Anything that came from a job, an agent or a person goes through clean()
// before it is printed, so it cannot move the cursor, retitle the window or hide
// text with bidirectional overrides.
char32_t next_codepoint(std::string_view, size_t &);
void put_utf8(string &, char32_t);
int codepoint_width(char32_t);
string clean(std::string_view, bool multiline);
int text_width(std::string_view);
string fit(std::string_view, int width, bool unicode = true);
string pad(std::string_view, int width);
std::vector<string> wrap(std::string_view, int width);
string first_line(const string &);
string title_of(const string &prompt, bool unicode = true);
string paint(const Style &, std::string_view sgr, std::string_view text);

long now_seconds();
string ago(const string &unix_seconds, long now);
string span(long seconds);

// Commands and help.
struct Command {
  const char *name, *group, *args, *summary, *usage, *details, *example;
};
const std::vector<Command> &commands();
const Command *find_command(const string &);
string closest_command(const string &);
void print_help(std::ostream &, const Style &, const string &topic, bool all = false);

// Errors print one plain sentence and, when there is one, the command that fixes it.
struct ErrorContext {
  bool raw = false; // --json: scripts match the original message
  string op, id, project, run;
};
ErrorContext &error_context();
string error_text(const string &message);

// Views of coordinator rows.
struct View {
  string note;
  string op, project, coordinator;
  bool prompt = false;   // show --prompt
  bool more = false;     // list/inbox had more rows than shown
  bool agent = false;    // running inside a job
  bool home = false;     // `orc` alone
  bool all = false;      // inbox --all
  int shown = 0;         // rows kept by the default terminal limit
  const Client *client = nullptr;
  Row request;
};
void render(std::ostream &, const Style &, const View &, const Rows &);
void render_version(std::ostream &, const Style &);
void render_intro(std::ostream &, const Style &);

// Program output for a terminal, one whole line at a time. REST keeps what comes after
// the last one. A line that was redrawn, such as a progress bar, shows its last state.
string plain_lines(string &rest, std::string_view bytes);
void follow_logs(const Client &, const Style &, Row request, bool raw);
} // namespace orc
