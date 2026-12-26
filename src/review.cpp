// The human end of a job: read its changes, merge them, go on from them, or close it.
#include "display.hpp"

namespace orc {
namespace {
bool here(const string &branch) {
  return !exec({"git", "show-ref", "--verify", "--quiet", "refs/heads/" + branch}).code;
}
// Jobs on this computer share this clone. The server keeps the branches of its own, and
// orc attach can add to them after we already have a copy.
string tip_of(const Client &c, const Row &t) {
  const auto &branch = t.at("branch");
  require(!branch.empty(), "job has no branch");
  require(branch.starts_with("orc/"), "invalid branch");
  if (!here(branch) || (hosted(c) && t.at("worker") == "oracle"))
    fetch_branch(c, branch);
  // A tag may have the same short name. Review and merge the exact branch tip.
  return git(".", {"rev-parse", "--verify", "refs/heads/" + branch + "^{commit}"});
}
bool contains(const string &commit) {
  return !exec({"git", "merge-base", "--is-ancestor", commit, "HEAD"}).code;
}
// Non-fast-forward merges can overwrite ignored files even with
// --no-overwrite-ignore. Check just the incoming additions, including
// renames and paths blocked by a local file in place of a directory.
void protect_local_files(const string &candidate) {
  const auto root = git(".", {"rev-parse", "--show-toplevel"});
  std::istringstream added(git(root, {"diff", "--no-renames", "--diff-filter=A", "--name-only",
                                    "-z", "HEAD..." + candidate, "--"}));
  const Args list{"--literal-pathspecs", "ls-files", "--others", "--directory", "--no-empty-directory", "--"};
  auto paths = list;
  auto check = [&] {
    if (paths.size() == list.size())
      return;
    auto files = git(root, paths);
    require(files.empty(), "merge would overwrite local files: " + files.substr(0, 500));
    paths = list;
  };
  for (string file; std::getline(added, file, '\0');) {
    fs::path path;
    for (const auto &part : fs::path(file)) {
      path /= part;
      auto status = fs::symlink_status(fs::path(root) / path);
      if (!fs::exists(status))
        break;
      if (!fs::is_directory(status) || path == file) {
        paths.push_back(path.generic_string());
        if (paths.size() >= 64)
          check();
        break;
      }
    }
  }
  check();
}
} // namespace

int diff(const Client &c, const Row &t, bool stat) {
  const auto candidate = tip_of(c, t);
  if (t.at("run_status") == "running")
    std::cerr << "Job " << t.at("id") << " is still working. This shows only what it has committed.\n";
  const auto &base = t.at("base");
  require(base.size() >= 40 && base.find_first_not_of("0123456789abcdef") == string::npos, "invalid base");
  Args cmd{"git", "diff"};
  if (stat)
    cmd.push_back("--stat");
  cmd.push_back(base + "..." + candidate);
  cmd.push_back("--");
  return terminal(cmd);
}

// Merges into the branch that is checked out here. It works or changes nothing.
string merge(const Client &c, const Row &t, const string &title) {
  const auto &id = t.at("id");
  require(t.at("status") == "review", "not in review");
  const auto candidate = tip_of(c, t);
  const auto target = git(".", {"symbolic-ref", "--short", "HEAD"});
  const auto merge_head = git(".", {"rev-parse", "--git-path", "MERGE_HEAD"});
  require(!fs::exists(merge_head), "another merge is in progress");
  if (!contains(candidate)) {
    require(git(".", {"status", "--porcelain", "--untracked-files=no"}).empty(), "commit or stash your own changes first");
    protect_local_files(candidate);
    auto done = exec({"git", "merge", "--no-ff", "--no-overwrite-ignore", "-q", "-m",
                      "Merge job " + id + ": " + title, candidate});
    if (done.code) {
      auto files = exec({"git", "diff", "--name-only", "--diff-filter=U"}).out;
      if (fs::exists(merge_head)) {
        require(git(".", {"rev-parse", "--verify", "MERGE_HEAD"}) == candidate &&
                    !exec({"git", "merge", "--abort"}).code,
                "could not roll back the merge, inspect git status");
      }
      std::replace(files.begin(), files.end(), '\n', ' ');
      fail("merge stopped, nothing changed: " + (files.empty() ? done.out + done.error : "conflicts in " + files));
    }
    require(contains(candidate), "merge incomplete, inspect git status");
  }
  const auto commit = git(".", {"rev-parse", "--short", "HEAD"});
  c.ask("resolve", {{"id", id}, {"run", t.at("run")}, {"body", "Merged into " + target + " as " + commit}});
  return "Merged job " + id + " into " + target + " (" + commit + ").";
}

// The assignment of a new agent that goes on where this job ended, in the same place. It
// starts from the job's branch, or from HEAD if that has nothing new.
Row follow_up(const Client &c, const Row &t, const string &text) {
  const auto &branch = t.at("branch");
  const bool oracle = t.at("worker") == "oracle";
  string tip, tags, machine = oracle ? "oracle" : "";
  if (!branch.empty() && (here(branch) || (oracle && hosted(c)))) {
    try {
      tip = tip_of(c, t);
    } catch (const std::exception &e) {
      // The server gets no branch from a job that changed nothing.
      if (string(e.what()).find("couldn't find remote ref") == string::npos)
        throw;
    }
  }
  if (!tip.empty() && contains(tip))
    tip.clear();
  std::istringstream all(t.at("tags"));
  for (string tag; std::getline(all, tag, ',');)
    if (tag.starts_with('@'))
      machine = tag.substr(1);
    else
      tags += (tags.empty() ? "" : ",") + tag;
  auto part = [](const string &title, string body) {
    if (size_t end = 16000; body.size() > end) {
      while ((body[end] & 0xC0) == 0x80) // not inside a character
        --end;
      body.resize(end);
    }
    return body.empty() ? "" : "\n\n" + title + ":\n" + body;
  };
  return {{"agent", t.at("agent")}, {"model", t.at("model")}, {"machine", machine}, {"tags", tags},
          {"base", tip.empty() ? git(".", {"rev-parse", "HEAD"}) : tip}, {"branch", tip.empty() ? "" : branch},
          {"prompt", text + "\n\n---\nThis continues earlier job " + t.at("id") + "." +
                         (tip.empty() ? "" : " Its changes are already in the commit you start from.") +
                         part("The earlier task", t.at("prompt")) +
                         part("The earlier report", t.at("memo") == t.at("detail") ? "" : t.at("memo"))}};
}

// Empty when nothing would be forgotten by closing the job.
string unmerged(const Row &t) {
  const auto &branch = t.at("branch");
  if (branch.empty() || !here(branch) || contains("refs/heads/" + branch))
    return "";
  return "Its changes are not merged. They stay on " + branch;
}
} // namespace orc
