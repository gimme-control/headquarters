// The human end of a job: read its changes, merge them, or close it.
#include "display.hpp"

namespace orc {
namespace {
bool here(const string &branch) {
  return !exec({"git", "show-ref", "--verify", "--quiet", "refs/heads/" + branch}).code;
}
// Jobs on this computer share this clone. The server keeps the branches of its own, and
// orc attach can add to them after we already have a copy.
string branch_of(const Client &c, const Row &t) {
  const auto &branch = t.at("branch");
  require(!branch.empty(), "job has no branch");
  require(branch.starts_with("orc/"), "invalid branch");
  if (!here(branch) || (hosted(c) && t.at("worker") == "oracle"))
    fetch_branch(c, branch);
  return branch;
}
bool contains(const string &commit) {
  return !exec({"git", "merge-base", "--is-ancestor", commit, "HEAD"}).code;
}
} // namespace

int diff(const Client &c, const Row &t, bool stat) {
  const auto branch = branch_of(c, t);
  if (t.at("run_status") == "running")
    std::cerr << "Job " << t.at("id") << " is still working. This shows only what it has committed.\n";
  const auto &base = t.at("base");
  require(base.size() >= 40 && base.find_first_not_of("0123456789abcdef") == string::npos, "invalid base");
  Args cmd{"git", "diff"};
  if (stat)
    cmd.push_back("--stat");
  cmd.push_back(base + "..." + branch);
  cmd.push_back("--");
  return terminal(cmd);
}

// Merges into the branch that is checked out here. It works or changes nothing.
string merge(const Client &c, const Row &t, const string &title) {
  const auto &id = t.at("id");
  require(t.at("status") == "review", "not in review");
  const auto branch = branch_of(c, t);
  const auto target = git(".", {"symbolic-ref", "--short", "HEAD"});
  if (!contains(branch)) {
    require(git(".", {"status", "--porcelain", "--untracked-files=no"}).empty(), "commit or stash your own changes first");
    auto done = exec({"git", "merge", "--no-ff", "-q", "-m", "Merge job " + id + ": " + title, branch});
    if (done.code) {
      auto files = exec({"git", "diff", "--name-only", "--diff-filter=U"}).out;
      exec({"git", "merge", "--abort"});
      std::replace(files.begin(), files.end(), '\n', ' ');
      fail("merge stopped, nothing changed: " + (files.empty() ? done.out + done.error : "conflicts in " + files));
    }
  }
  const auto commit = git(".", {"rev-parse", "--short", "HEAD"});
  c.ask("resolve", {{"id", id}, {"body", "Merged into " + target + " as " + commit}});
  return "Merged job " + id + " into " + target + " (" + commit + ").";
}

// Empty when nothing would be forgotten by closing the job.
string unmerged(const Row &t) {
  const auto &branch = t.at("branch");
  if (branch.empty() || !here(branch) || contains(branch))
    return "";
  return "Its changes are not merged. They stay on " + branch;
}
} // namespace orc
