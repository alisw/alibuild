#!/usr/bin/env python3
import yaml
from os.path import exists
import hashlib
from glob import glob
from os.path import basename, join, isdir, islink
import sys
import os
import re
import platform

from datetime import datetime
from collections import OrderedDict
from shlex import quote
from typing import Optional

from alibuild_helpers.cmd import getoutput
from alibuild_helpers.git import git
from alibuild_helpers.log import warning, dieOnError


class SpecError(Exception):
  pass


def call_ignoring_oserrors(function, *args, **kwargs):
  try:
    return function(*args, **kwargs)
  except OSError:
    return None


def symlink(link_target, link_name):
  """Match the behaviour of `ln -nsf LINK_TARGET LINK_NAME`, without having to fork.

  Create a new symlink named LINK_NAME pointing to LINK_TARGET. If LINK_NAME
  is a directory, create a symlink named basename(LINK_TARGET) inside it.
  """
  # If link_name is a symlink pointing to a directory, isdir() will return True.
  if isdir(link_name) and not islink(link_name):
    link_name = join(link_name, basename(link_target))
  call_ignoring_oserrors(os.unlink, link_name)
  os.symlink(link_target, link_name)


asList = lambda x : x if type(x) == list else [x]


def plain_data(value):
  """Recursively turn OrderedDicts into plain dicts, so a parsed spec fragment can
  be re-serialised with yaml.safe_dump (which refuses to represent OrderedDict)."""
  if isinstance(value, dict):
    return {key: plain_data(item) for key, item in value.items()}
  if isinstance(value, list):
    return [plain_data(item) for item in value]
  return value


def topological_sort(specs):
  """Topologically sort specs so that dependencies come before the packages that depend on them.

  This function returns a generator, yielding package names in order.

  The algorithm used here was adapted from:
  http://www.stoimen.com/blog/2012/10/01/computer-algorithms-topological-sort-of-a-graph/
  """
  edges = [(spec["package"], dep) for spec in specs.values() for dep in spec["requires"]]
  leaves = [spec["package"] for spec in specs.values() if not spec["requires"]]
  while leaves:
    current_package = leaves.pop(0)
    yield current_package
    # Find every package that depends on the current one.
    new_leaves = {pkg for pkg, dep in edges if dep == current_package}
    # Stop blocking packages that depend on the current one...
    edges = [(pkg, dep) for pkg, dep in edges if dep != current_package]
    # ...but keep blocking those that still depend on other stuff!
    leaves.extend(new_leaves - {pkg for pkg, _ in edges})
  # If we have any edges left, we have a cycle
  if edges:
    # Find a cycle by following dependencies
    cycle = []
    start = edges[0][0]  # Start with any remaining package
    current = start
    max_iter = 10000 # Prevent infinite loops
    while max_iter > 0:
      max_iter -= 1
      cycle.append(current)
      # Find what current depends on
      for pkg, dep in edges:
        if pkg == current:
          current = dep
          break
      if current in cycle:  # We found a cycle
        cycle = cycle[cycle.index(current):]  # Trim to just the cycle
        dieOnError(True, "Dependency cycle detected: " + " -> ".join(cycle + [cycle[0]]))
      if current == start:  # We've gone full circle
        raise RuntimeError("Internal error: cycle detection failed")
    assert False, "Unreachable error: cycle detection failed"


def resolve_store_path(architecture, spec_hash):
  """Return the path where a tarball with the given hash is to be stored.

  The returned path is relative to the working directory (normally sw/) or the
  root of the remote store.
  """
  return "/".join(("TARS", architecture, "store", spec_hash[:2], spec_hash))


def resolve_links_path(architecture, package):
  """Return the path where symlinks for the given package are to be stored.

  The returned path is relative to the working directory (normally sw/) or the
  root of the remote store.
  """
  return "/".join(("TARS", architecture, package))


def resolve_cas_path(content_hash, algo="sha256"):
  """Return the store path for a content-addressed blob (REAPI-style CAS).

  Unlike resolve_store_path(), which is keyed by the *action* hash (a hash of
  the recipe and its inputs), this is keyed by a hash of the blob's actual
  bytes. The path is sharded on the first two hex characters of the hash, like
  the action store, to keep directory fan-out manageable on local mirrors.

  The returned path is relative to the working directory or the root of the
  remote store.
  """
  return "/".join(("cas", algo, content_hash[:2], content_hash))


def resolve_ac_path(architecture, action_hash):
  """Return the store path for an Action Cache entry (REAPI-style AC).

  The entry is keyed by the action hash (spec["remote_revision_hash"]) and
  records what produced the artifact, so the CAS can be reconstructed from it.

  The returned path is relative to the working directory or the root of the
  remote store.
  """
  return "/".join(("ac", architecture, action_hash[:2], action_hash + ".json"))


def file_digest(path, algo="sha256", _chunk_size=1 << 20):
  """Return the hex digest of the bytes of the file at the given path.

  Used to content-address tarballs and recipe blobs for the CAS.
  """
  hasher = hashlib.new(algo)
  with open(path, "rb") as fileobj:
    for chunk in iter(lambda: fileobj.read(_chunk_size), b""):
      hasher.update(chunk)
  return hasher.hexdigest()


def default_builder_image(architecture):
  """Return the default builder container image for an architecture, e.g.
  registry.cern.ch/alisw/slc8-builder. Shared by the build (to pick the docker
  image) and by store migration (to supply a container for legacy releases)."""
  distro = architecture.split("_")[0]
  cpu_suffix = "-arm" if architecture.endswith("_aarch64") else ""
  return "registry.cern.ch/alisw/%s%s-builder" % (distro, cpu_suffix)


def docker_platform_for(architecture):
  """Return the OCI platform (e.g. 'linux/amd64') for an aliBuild architecture,
  so a container run selects the image variant matching the *target* rather than
  the host. This matters when they differ -- e.g. an x86-64 builder image on an
  arm64 host with Apple's `container`, which (unlike Docker) refuses to cross-run
  without an explicit --platform. Returns None if the architecture is unknown."""
  arch = (architecture or "").lower()
  if "aarch64" in arch or "arm64" in arch:
    return "linux/arm64"
  if "x86-64" in arch or "x86_64" in arch or "amd64" in arch:
    return "linux/amd64"
  return None


def short_commit_hash(spec):
  """Shorten the spec's commit hash to make it more human-readable.

  This is complicated by the fact that the commit_hash property is not
  necessarily a commit hash, but might be a tag name. If it is a tag name,
  return it as-is, else assume it is actually a commit hash and shorten it.
  """
  if spec["tag"] == spec["commit_hash"]:
    return spec["commit_hash"]
  return spec["commit_hash"][:10]


# Date fields to substitute: they are zero-padded
now = datetime.now()
nowKwds = { "year": str(now.year),
            "month": str(now.month).zfill(2),
            "day": str(now.day).zfill(2),
            "hour": str(now.hour).zfill(2) }

def resolve_version(spec, defaults, branch_basename, branch_stream):
  """Expand the version replacing the following keywords:

  - %(commit_hash)s
  - %(short_hash)s
  - %(tag)s
  - %(branch_basename)s
  - %(branch_stream)s
  - %(tag_basename)s
  - %(defaults_upper)s
  - %(year)s
  - %(month)s
  - %(day)s
  - %(hour)s

  with the calculated content.
  """
  defaults_upper = defaults != "release" and "_" + defaults.upper().replace("-", "_") or ""
  commit_hash = spec.get("commit_hash", "hash_unknown")
  tag = str(spec.get("tag", "tag_unknown"))
  return spec["version"] % {
    "commit_hash": commit_hash,
    "short_hash": commit_hash[0:10],
    "tag": tag,
    "branch_basename": branch_basename,
    "branch_stream": branch_stream or tag,
    "tag_basename": basename(tag),
    "defaults_upper": defaults_upper,
    **nowKwds,
  }

def resolve_tag(spec):
  """Expand the tag, replacing the following keywords:
  - %(year)s
  - %(month)s
  - %(day)s
  - %(hour)s
  """
  return spec["tag"] % nowKwds


def normalise_multiple_options(option, sep=","):
  return [x for x in ",".join(option).split(sep) if x]

def pruneWorkdirFromPaths(workDir):
  """Remove workDir entries from PATH, LD_LIBRARY_PATH, and DYLD_LIBRARY_PATH."""
  for x in ["PATH", "LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH"]:
    if x not in os.environ:
      continue
    workDirEscaped = re.escape("%s" % workDir) + "[^:]*:?"
    os.environ[x] = re.sub(workDirEscaped, "", os.environ[x])


def pruneVersionEnvVars():
  """Remove all *_VERSION environment variables except ALIBUILD_VERSION."""
  for x in list(os.environ.keys()):
    if x.endswith("_VERSION") and x != "ALIBUILD_VERSION":
      os.environ.pop(x)


def prunePaths(workDir):
  pruneWorkdirFromPaths(workDir)
  pruneVersionEnvVars()

def validateSpec(spec):
  if not spec:
    raise SpecError("Empty recipe.")
  if type(spec) != OrderedDict:
    raise SpecError("Not a YAML key / value.")
  if "package" not in spec:
    raise SpecError("Missing package field in header.")

# Use this to check if a given spec is compatible with the given default
def validateDefaults(finalPkgSpec, defaults):
  if "valid_defaults" not in finalPkgSpec:
    return (True, "", [])
  validDefaults = asList(finalPkgSpec["valid_defaults"])
  nonStringDefaults = [x for x in validDefaults if not type(x) == str]
  if nonStringDefaults:
    return (False, "valid_defaults needs to be a string or a list of strings. Found %s." % nonStringDefaults, [])
  if defaults in validDefaults:
    return (True, "", validDefaults)
  return (False, "Cannot compile %s with `%s' default. Valid defaults are\n%s" % 
                  (finalPkgSpec["package"],
                   defaults,
                   "\n".join([" - " + x for x in validDefaults])), validDefaults)


def doDetectArch(hasOsRelease, osReleaseLines, platformTuple, platformSystem, platformProcessor):
  if platformSystem == "Darwin":
    processor = platformProcessor
    if not processor:
      if platform.machine() == "x86_64":
        processor = "x86-64"
      else:
        processor = "arm64"
    return "osx_%s" % processor.replace("_", "-")
  distribution, version, flavour = platformTuple
  distribution = distribution.lower()
  # If platform.dist does not return something sensible,
  # let's try with /etc/os-release
  if distribution not in ["ubuntu", "red hat enterprise linux", "redhat", "centos", "almalinux", "rocky linux", "rhel"] and hasOsRelease:
    for x in osReleaseLines:
      key, is_prop, val = x.partition("=")
      if not is_prop:
        continue
      val = val.strip("\n \"'")
      if key == "ID":
        distribution = val.lower()
      if key == "VERSION_ID":
        version = val

  if distribution == "ubuntu":
    major, _, minor = version.partition(".")
    version = major + minor
  elif distribution == "debian":
    # http://askubuntu.com/questions/445487/which-ubuntu-version-is-equivalent-to-debian-squeeze
    debian_ubuntu = {"7": "1204", "8": "1404", "9": "1604", "10": "1804", "11": "2004"}
    if version in debian_ubuntu:
      distribution = "ubuntu"
      version = debian_ubuntu[version]
  elif distribution in ["redhat", "red hat enterprise linux", "centos", "almalinux", "rocky linux", "rhel"]:
    distribution = "slc"

  processor = platformProcessor
  if not processor:
    # Sometimes platform.processor returns an empty string
    processor = getoutput(("uname", "-m")).strip()

  return "{distro}{version}_{machine}".format(
    distro=distribution, version=version.split(".")[0],
    machine=processor.replace("_", "-"))

# Try to guess a good platform. This does not try to cover all the
# possibly compatible linux distributions, but tries to get right the
# common one, obvious one. If you use a Unknownbuntu which is compatible
# with Ubuntu 15.10 you will still have to give an explicit platform
# string. 
#
# FIXME: we should have a fallback for lsb_release, since platform.dist
# is going away.
def detectArch():
  try:
    with open("/etc/os-release") as osr:
      osReleaseLines = osr.readlines()
    hasOsRelease = True
  except OSError:
    osReleaseLines = []
    hasOsRelease = False
  try:
    if platform.system() == "Darwin":
      if platform.machine() == "x86_64":
        return "osx_x86-64"
      else:
        return "osx_arm64"
  except Exception:
    pass
  try:
    import distro
    platformTuple = distro.linux_distribution()
    platformSystem = platform.system()
    platformProcessor = platform.processor()
    if not platformProcessor or " " in platformProcessor:
      platformProcessor = platform.machine()
    return doDetectArch(hasOsRelease, osReleaseLines, platformTuple, platformSystem, platformProcessor)
  except Exception:
    return doDetectArch(hasOsRelease, osReleaseLines, ["unknown", "", ""], "", "")

def filterByArchitectureDefaults(arch, defaults, requires):
  for r in requires:
    require, matcher = ":" in r and r.split(":", 1) or (r, ".*")
    if matcher.startswith("defaults="):
      wanted = matcher[len("defaults="):]
      if re.match(wanted, defaults):
        yield require
    if re.match(matcher, arch):
      yield require

def disabledByArchitectureDefaults(arch, defaults, requires):
  for r in requires:
    require, matcher = ":" in r and r.split(":", 1) or (r, ".*")
    if matcher.startswith("defaults="):
      wanted = matcher[len("defaults="):]
      if not re.match(wanted, defaults):
        yield require
    elif not re.match(matcher, arch):
      yield require

def readDefaults(configDir, defaults, error, architecture):
  defaultsFilename = resolveDefaultsFilename(defaults, configDir)
  if not defaultsFilename:
    error("Default `%s' does not exists. Viable options:\n%s" %
          (defaults or "<no defaults specified>",
           "\n".join("- " + basename(x).replace("defaults-", "").replace(".sh", "")
                     for x in glob(join(configDir, "defaults-*.sh")))))
  err, defaultsMeta, defaultsBody = parseRecipe(getRecipeReader(defaultsFilename))
  if err:
    error(err)
    sys.exit(1)
  # arch_env: {<regex>: {VAR: value}}, applied over env for every regex that
  # matches the architecture (re.match, as for "pkg:<regex>" requirements).
  # It lives in the header because aliBuild versions that predate it ignore
  # it there: they keep the plain env, which then acts as the fallback. And
  # the header is not part of any hash, so an architecture no regex matches
  # (Linux, for an "osx.*" entry) keeps exactly the hashes it had.
  archEnv = defaultsMeta.get("arch_env") or {}
  if not isinstance(archEnv, dict) or \
     not all(isinstance(v, dict) for v in archEnv.values()):
    error("In %s: arch_env must map architecture regexes to dictionaries "
          "of variables" % defaultsFilename)
    sys.exit(1)
  for matcher, env in archEnv.items():
    if re.match(matcher, architecture):
      defaultsMeta.setdefault("env", OrderedDict()).update(env)
  archDefaults = f"{configDir}/defaults-{architecture}.sh"
  if exists(archDefaults):
    # Up to v2.0.5 the general defaults were parsed a second time here instead
    # of this file, and merging their "disable" list raised AttributeError:
    # those versions fail on any architecture that has such a file, so prefer
    # arch_env above for as long as they are in use.
    err, archMeta, archBody = parseRecipe(getRecipeReader(archDefaults))
    if err:
      error(err)
      sys.exit(1)
    for x in ["env", "overrides"]:
      if archMeta.get(x):
        defaultsMeta.setdefault(x, OrderedDict()).update(archMeta[x])
    if archMeta.get("disable"):
      defaultsMeta["disable"] = asList(defaultsMeta.get("disable", [])) + \
        asList(archMeta["disable"])
    defaultsBody += "\n# Architecture defaults\n" + archBody
  return (defaultsMeta, defaultsBody)


def getRecipeReader(url:str , dist=None):
  m = re.search(r'^dist:(.*)@([^@]+)$', url)
  if m and dist:
    return GitReader(url, dist)
  else:
    return FileReader(url)

# Read a recipe from a file
class FileReader:
  def __init__(self, url) -> None:
    self.url = url
  def __call__(self):
    return open(self.url).read()

# Read a recipe from a git repository using git show.
class GitReader:
  def __init__(self, url, configDir) -> None:
    self.url, self.configDir = url, configDir
  def __call__(self):
    m = re.search(r'^dist:(.*)@([^@]+)$', self.url)
    fn, gh = m.groups()
    err, d = git(("show", f"{gh}:{fn.lower()}.sh"),
                 directory=self.configDir, check=False)
    if err:
      raise RuntimeError("Cannot read recipe {fn} from reference {gh}.\n"
                         "Make sure you run first (this will not alter your recipes):\n"
                         "  cd {dist} && git remote update -p && git fetch --tags"
                         .format(dist=self.configDir, gh=gh, fn=fn))
    return d

def yamlLoad(s):
  class YamlSafeOrderedLoader(yaml.SafeLoader):
    pass
  def construct_mapping(loader, node):
    loader.flatten_mapping(node)
    return OrderedDict(loader.construct_pairs(node))
  YamlSafeOrderedLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
                                        construct_mapping)
  return yaml.load(s, YamlSafeOrderedLoader)

def yamlDump(s):
  class YamlOrderedDumper(yaml.SafeDumper):
    pass
  def represent_ordereddict(dumper, data):
    rep = []
    for k,v in data.items():
      k = dumper.represent_data(k)
      v = dumper.represent_data(v)
      rep.append((k, v))
    return yaml.nodes.MappingNode('tag:yaml.org,2002:map', rep)
  YamlOrderedDumper.add_representer(OrderedDict, represent_ordereddict)
  return yaml.dump(s, Dumper=YamlOrderedDumper)

def parseRecipe(reader):
  assert(reader.__call__)
  err, spec, recipe = (None, None, None)
  try:
    d = reader()
    header,recipe = d.split("---", 1)
    spec = yamlLoad(header)
    validateSpec(spec)
    # Retain the full recipe text (header + body) so it can be archived in the
    # CAS and used to reconstruct the build later. spec["recipe"] (set by the
    # caller) is only the build body; the header fields are parsed out of it.
    spec["fullRecipe"] = d
  except RuntimeError as e:
    err = str(e)
  except OSError as e:
    err = str(e)
  except SpecError as e:
    err = f"Malformed header for {reader.url}\n{str(e)}"
  except yaml.scanner.ScannerError as e:
    err = f"Unable to parse {reader.url}\n{str(e)}"
  except yaml.parser.ParserError as e:
    err = f"Unable to parse {reader.url}\n{str(e)}"
  except ValueError:
    err = "Unable to parse %s. Header missing." % reader.url
  return err, spec, recipe

# (Almost pure part of the defaults parsing)
# Override defaultsGetter for unit tests.
def parseDefaults(disable, defaultsGetter, log):
  defaultsMeta, defaultsBody = defaultsGetter()
  # Defaults are actually special packages. They can override metadata
  # of any other package and they can disable other packages. For
  # example they could decide to switch from ROOT 5 to ROOT 6 and they
  # could disable alien for O2. For this reason we need to parse their
  # metadata early and extract the override and disable data.
  defaultsDisable = asList(defaultsMeta.get("disable", []))
  for x in defaultsDisable:
    log("Package %s has been disabled by current default.", x)
  disable.extend(defaultsDisable)
  if type(defaultsMeta.get("overrides", OrderedDict())) != OrderedDict:
    return ("overrides should be a dictionary", None, None)
  overrides, taps = OrderedDict(), {}
  commonEnv = {"env": defaultsMeta["env"]} if "env" in defaultsMeta else {}
  overrides["defaults-release"] = commonEnv
  for k, v in defaultsMeta.get("overrides", {}).items():
    f = k.split("@", 1)[0].lower()
    if "@" in k:
      taps[f] = "dist:"+k
    overrides[f] = dict(**(v or {}))
  return (None, overrides, taps)

def checkForFilename(taps: dict, pkg: str, d: str):
  return taps.get(pkg, join(d, f"{pkg}.sh"))

def getPkgDirs(configDir):
  configPath = os.environ.get("BITS_PATH", "").rstrip(":") + ":"
  pkgDirs = [join(configDir, d) for d in configPath.lstrip(":").split(":")]
  return pkgDirs

def resolveFilename(taps: dict, pkg: str, configDir: str):
  # A recipe pinned in the defaults' overrides (PKG@<ref>) is read with
  # "git show" from the -c repository: it is not a file to look for, and no
  # BITS_PATH directory can shadow it.
  if pkg in taps:
    return (taps[pkg], os.path.abspath(configDir))
  for d in getPkgDirs(configDir):
    filename = checkForFilename(taps, pkg, d)
    if os.path.exists(filename):
      return (filename, os.path.abspath(d))
  return (None, None)

def resolveDefaultsFilename(defaults, configDir) -> Optional[str]:
  for d in getPkgDirs(configDir):
    filename = join(d, f"defaults-{defaults}.sh")
    if os.path.exists(filename):
      return filename

def getPackageList(packages, specs, configDir, preferSystem, noSystem,
                   architecture, disable, defaults, performPreferCheck, performRequirementCheck,
                   performValidateDefaults, overrides, taps: dict, log, force_rebuild=()):
  systemPackages = set()
  ownPackages = set()
  failedRequirements = set()
  # Specs of packages satisfied from the system -- both prefer_system packages
  # taken from the host and system_requirement packages (make, yacc-like, ...)
  # whose check passes. These produce no tarball but ARE actions: their check
  # must run to validate the build host. Captured here (regardless of --no-system,
  # since a required system tool must be validated even when everything else is
  # built) so the reapi backend can record them as validate-system AC entries and
  # dependents can reference them. Keyed by package name -> its (full) spec.
  systemPackageSpecs = {}
  testCache = {}
  requirementsCache = {}
  trackingEnvCache = {}
  packages = packages[:]
  validDefaults = []  # empty list: all OK; None: no valid default; non-empty list: list of valid ones
  while packages:
    p = packages.pop(0)
    if p in specs or (p == "defaults-release" and ("defaults-" + defaults) in specs):
      continue

    # We rewrite all defaults to "defaults-release", so load the correct
    # defaults package here.
    # The reason for this rewriting is (I assume) so that packages that are
    # not overridden by some defaults can be shared with other defaults, since
    # they will end up with the same hash. The defaults must be called
    # "defaults-release" for this to work, since the defaults are a dependency
    # and all dependencies' names go into a package's hash.
    pkg_filename = ("defaults-" + defaults) if p == "defaults-release" else p.lower()

    filename, pkgdir = resolveFilename(taps, pkg_filename, configDir)

    dieOnError(not filename, f"Package {p} not found in {configDir}")
    assert(filename is not None)

    err, spec, recipe = parseRecipe(getRecipeReader(filename, configDir))
    dieOnError(err, err)
    # Unless there was an error, both spec and recipe should be valid.
    # otherwise the error should have been caught above.
    assert(spec is not None)
    assert(recipe is not None)
    dieOnError(spec["package"].lower() != pkg_filename,
               "{}.sh has different package field: {}".format(p, spec["package"]))
    spec["pkgdir"] = pkgdir

    if p == "defaults-release":
      # Re-rewrite the defaults' name to "defaults-release". Everything auto-
      # depends on "defaults-release", so we need something with that name.
      spec["package"] = "defaults-release"

      # Never run the defaults' recipe, to match previous behaviour.
      # Warn if a non-trivial recipe is found (i.e., one with any non-comment lines).
      for line in map(str.strip, recipe.splitlines()):
        if line and not line.startswith("#"):
          warning("%s.sh contains a recipe, which will be ignored", pkg_filename)
      recipe = ""

    dieOnError(spec["package"] != p,
               "{} should be spelt {}.".format(p, spec["package"]))

    # If an override fully matches a package, we apply it. This means
    # you can have multiple overrides being applied for a given package.
    for override in overrides:
      # We downcase the regex in parseDefaults(), so downcase the package name
      # as well. FIXME: This is probably a bad idea; we should use
      # re.IGNORECASE instead or just match case-sensitively.
      if not re.fullmatch(override, p.lower()):
        continue
      log("Overrides for package %s: %s", spec["package"], overrides[override])
      spec.update(overrides.get(override, {}) or {})

    # If --always-prefer-system is passed or if prefer_system is set to true
    # inside the recipe, use the script specified in the prefer_system_check
    # stanza to see if we can use the system version of the package.
    systemRE = spec.get("prefer_system", "(?!.*)")
    try:
      systemREMatches = re.match(systemRE, architecture)
    except TypeError:
      dieOnError(True, "Malformed entry prefer_system: {} in {}".format(systemRE, spec["package"]))

    noSystemList = []
    if noSystem == "*":
      noSystemList = [spec["package"]]
    elif noSystem is not None:
      noSystemList = noSystem.split(",")
    systemExcluded = (spec["package"] in noSystemList)
    allowSystemPackageUpload = spec.get("allow_system_package_upload", False)
    # Fill the track env with the actual result from executing the script.
    for env, trackingCode in spec.get("track_env", {}).items():
      key = spec["package"] + env
      if key not in trackingEnvCache:
        status, out = performPreferCheck(spec, trackingCode)
        dieOnError(status, f"Error while executing track_env for {key}: {trackingCode} => {out}")
        trackingEnvCache[key] = out
      spec["track_env"][env] = trackingEnvCache[key]

    if (not systemExcluded or allowSystemPackageUpload) and  (preferSystem or systemREMatches):
      requested_version = resolve_version(spec, defaults, "unavailable", "unavailable")
      cmd = "REQUESTED_VERSION={version}\n{check}".format(
        version=quote(requested_version),
        check=spec.get("prefer_system_check", "false"),
      ).strip()
      if spec["package"] not in testCache:
        testCache[spec["package"]] = performPreferCheck(spec, cmd)
      err, output = testCache[spec["package"]]
      if err:
        # prefer_system_check errored; this means we must build the package ourselves.
        ownPackages.add(spec["package"])
      else:
        # prefer_system_check succeeded; this means we should use the system package.
        match = re.search(r"^alibuild_system_replace:(?P<key>.*)$", output, re.MULTILINE)
        if not match and systemExcluded:
          # No replacement spec name given. Fall back to old system package
          # behaviour and just disable the package.
          ownPackages.add(spec["package"])
        elif not match and not systemExcluded:
          # No replacement spec name given. Fall back to old system package
          # behaviour and just disable the package.
          systemPackages.add(spec["package"])
          systemPackageSpecs[spec["package"]] = spec
          disable.append(spec["package"])
        elif match:
          # The check printed the name of a replacement; use it.
          key = match.group("key").strip()
          replacement = None
          for replacement_matcher in spec["prefer_system_replacement_specs"]:
            if re.match(replacement_matcher, key):
              replacement = spec["prefer_system_replacement_specs"][replacement_matcher]
              break
          if replacement:
            # We must keep the package name the same, since it is used to
            # specify dependencies.
            replacement["package"] = spec["package"]
            # The version is required for all specs. What we put there will
            # influence the package's hash, so allow the user to override it.
            replacement.setdefault("version", requested_version)
            spec = replacement
            # Allows generalising the version based on the actual key provided
            spec["version"] = spec["version"].replace("%(key)s", key)
            # We need the key to inject the version into the replacement recipe later.
            spec["key"] = key
            # The check can also print, possibly multiple times each,
            # alibuild_system_replace_requires/_build_requires/_track_env to
            # append to the replacement spec. This lets a single replacement be
            # parametrised by what the check actually found on the host. Do this
            # before rendering fullRecipe below, so the injected values are part
            # of the replacement's hash.
            for what in ("requires", "build_requires"):
              extras = [dep.strip() for dep in
                        re.findall(r"^alibuild_system_replace_%s:(?P<dep>.*)$" % what,
                                   output, re.MULTILINE)]
              if extras:
                deps = list(spec.get(what) or [])
                deps += [dep for dep in extras if dep and dep not in deps]
                spec[what] = deps
            for extra in re.findall(r"^alibuild_system_replace_track_env:(?P<var>.*)$",
                                    output, re.MULTILINE):
              name, sep, value = extra.strip().partition("=")
              dieOnError(not sep or not name.strip(),
                         "Malformed alibuild_system_replace_track_env for {}: {} "
                         "(expected <NAME>=<value>)".format(spec["package"], extra.strip()))
              # Unlike the recipe's own track_env, the value is not shell code to
              # be run: the check has already computed it for us.
              spec.setdefault("track_env", OrderedDict())[name.strip()] = value
            # A replacement is a header fragment with no fullRecipe of its own;
            # without this every replaced package's validate-system node hashes ""
            # and they all collide. Render the *selected* replacement rather than
            # the original recipe, so a later python3.14 matcher does not invalidate
            # the python3.12 validation, which stays distinct via the key.
            # sort_keys=False preserves authored env/prepend_path order.
            header = {k: v for k, v in spec.items() if k not in ("recipe", "fullRecipe")}
            spec["fullRecipe"] = "%s---\n%s" % (
              yaml.safe_dump(plain_data(header), default_flow_style=False, sort_keys=False),
              spec.get("recipe", ""))
            recipe = replacement.get("recipe", "")
            # If there's an explicitly-specified recipe, we're still building
            # the package. If not, aliBuild will still "build" it, but it's
            # basically instantaneous, so report to the user that we're taking
            # it from the system.
            if recipe:
              ownPackages.add(spec["package"])
            else:
              systemPackages.add(spec["package"])
              systemPackageSpecs[spec["package"]] = spec
          else:
            warning(f"Could not find named replacement spec for {spec['package']}: {key}, "
                    "falling back to building the package ourselves.")

    dieOnError(("system_requirement" in spec) and recipe.strip("\n\t "),
               "System requirements %s cannot have a recipe" % spec["package"])
    if re.match(spec.get("system_requirement", "(?!.*)"), architecture):
      cmd = spec.get("system_requirement_check", "false")
      if spec["package"] not in requirementsCache:
        requirementsCache[spec["package"]] = performRequirementCheck(spec, cmd.strip())

      err, output = requirementsCache[spec["package"]]
      if err:
        failedRequirements.update([spec["package"]])
        spec["version"] = "failed"
      else:
        # A satisfied system_requirement (make, yacc-like, ...): disabled from the
        # build (it has no recipe body), but recorded as a validate-system action
        # so reconstruct can materialise its recipe and re-run the check.
        disable.append(spec["package"])
        systemPackageSpecs[spec["package"]] = spec

    spec["disabled"] = list(disable)
    if spec["package"] in disable:
      continue

    # Check whether the package is compatible with the specified defaults
    if validDefaults is not None:
      (ok,msg,valid) = performValidateDefaults(spec)
      if valid:
        validDefaults = [ v for v in validDefaults if v in valid ] if validDefaults else valid[:]
        if not validDefaults:
          validDefaults = None  # no valid default works for all current packages

    # For the moment we treat build_requires just as requires.
    fn = lambda what: disabledByArchitectureDefaults(architecture, defaults, spec.get(what, []))
    spec["disabled"] += [x for x in fn("requires")]
    spec["disabled"] += [x for x in fn("build_requires")]
    fn = lambda what: filterByArchitectureDefaults(architecture, defaults, spec.get(what, []))
    # The arch-filtered requires *before* system/disabled ones are removed, so we
    # can recover which of this package's dependencies are system actions once the
    # full system set is known (a system dep may be resolved after its dependent).
    spec["arch_requires"] = list(fn("requires")) + list(fn("build_requires"))
    spec["requires"] = [x for x in fn("requires") if x not in disable]
    spec["build_requires"] = [x for x in fn("build_requires") if x not in disable]
    if spec["package"] != "defaults-release":
      spec["build_requires"].append("defaults-release")
    spec["runtime_requires"] = spec["requires"]
    spec["requires"] = spec["runtime_requires"] + spec["build_requires"]
    # Check that version is a string
    dieOnError(not isinstance(spec["version"], str),
               "In recipe \"%s\": version must be a string" % p)
    spec["tag"] = spec.get("tag", spec["version"])
    spec["version"] = spec["version"].replace("/", "_")
    spec["recipe"] = recipe.strip("\n")
    if spec["package"] in force_rebuild:
      spec["force_rebuild"] = True
    specs[spec["package"]] = spec
    packages += spec["requires"]

  # Now that every package is resolved, record for each built package which of its
  # (arch-filtered) dependencies turned out to be system actions. These are dropped
  # from spec["requires"] (they are not built), but the reapi backend records them
  # in the AC entry's deps so reconstruct can walk to their validate-system entry,
  # materialise the recipe and re-run the check on the host.
  for spec in specs.values():
    spec["system_requires"] = sorted({r for r in spec.get("arch_requires", [])
                                      if r in systemPackageSpecs})
  return (systemPackages, ownPackages, failedRequirements, validDefaults,
          systemPackageSpecs)


class Hasher:
  def __init__(self) -> None:
    self.h = hashlib.sha1()
  def __call__(self, txt):
    if not type(txt) == bytes:
      txt = txt.encode('utf-8', 'ignore')
    self.h.update(txt)
  def hexdigest(self):
    return self.h.hexdigest()
  def copy(self):
    new_hasher = Hasher()
    new_hasher.h = self.h.copy()
    return new_hasher
