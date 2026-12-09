"""Sync backends for alibuild."""

import glob
import hashlib
import os
import os.path
import re
import sys
import time
import requests
from concurrent.futures import ThreadPoolExecutor, as_completed
from requests.exceptions import RequestException
from urllib.parse import quote

from alibuild_helpers.cmd import execute
from alibuild_helpers.log import debug, info, warning, error, dieOnError, ProgressPrint, byte_progress
from alibuild_helpers.utilities import resolve_store_path, resolve_links_path, symlink


def remote_from_url(read_url, write_url, architecture, work_dir, insecure=False,
                    ac_url="", ac_write_url="", storage="ephemeral",
                    sign_url="", sign_token="", sign_token_file="", signer="alibuild",
                    legacy_url="", cas_public_url=""):
  """Parse remote store URLs and return the correct RemoteSync instance for them."""
  if read_url.startswith("http"):
    return HttpRemoteSync(read_url, architecture, work_dir, insecure)
  if read_url.startswith("s3://"):
    return S3RemoteSync(read_url, write_url, architecture, work_dir)
  if read_url.startswith("reapi://"):
    # Lazy import: sync_reapi imports Boto3RemoteSync from here, so importing
    # sync.py must not pull it in at module load (and non-reapi runs never do).
    from alibuild_helpers.sync_reapi import REAPIRemoteSync
    return REAPIRemoteSync(read_url, write_url, architecture, work_dir, insecure,
                           ac_url, ac_write_url, storage,
                           sign_url=sign_url, sign_token=sign_token,
                           sign_token_file=sign_token_file, signer=signer,
                           legacyStore=legacy_url, casPublicUrl=cas_public_url)
  if read_url.startswith("b3://"):
    return Boto3RemoteSync(read_url, write_url, architecture, work_dir)
  if read_url.startswith("cvmfs://"):
    return CVMFSRemoteSync(read_url, None, architecture, work_dir)
  if read_url:
    return RsyncRemoteSync(read_url, write_url, architecture, work_dir)
  return NoRemoteSync()


class NoRemoteSync:
  """Helper class which does not do anything to sync"""
  def fetch_symlinks(self, spec) -> None:
    pass
  def fetch_tarball(self, spec) -> None:
    pass
  def upload_symlinks_and_tarball(self, spec) -> None:
    pass

class PartialDownloadError(Exception):
  def __init__(self, downloaded, size) -> None:
    self.downloaded = downloaded
    self.size = size
  def __str__(self):
    return "only %d out of %d bytes downloaded" % (self.downloaded, self.size)


class HttpRemoteSync:
  def __init__(self, remoteStore, architecture, workdir, insecure) -> None:
    self.remoteStore = remoteStore
    self.writeStore = ""
    self.architecture = architecture
    self.workdir = workdir
    self.insecure = insecure
    self.httpTimeoutSec = 15
    self.httpConnRetries = 4
    self.httpBackoff = 0.4

  def getRetry(self, url, dest=None, returnResult=False, log=True, session=None,
               progress=debug, redirect_base=None):
    get = session.get if session is not None else requests.get
    url = quote(url, safe=":/")
    for i in range(0, self.httpConnRetries):
      if i > 0:
        pauseSec = self.httpBackoff * (2 ** (i - 1))
        debug("GET %s failed: retrying in %.2f", url, pauseSec)
        time.sleep(pauseSec)
        # If the download has failed, enable debug output, even if it was
        # disabled before. We disable debug output for e.g. symlink downloads
        # to make sure the output log isn't overwhelmed. If the download
        # failed, we want to know about it, though. Note that aliBuild has to
        # be called with --debug for this to take effect.
        log = True
      try:
        if log:
          debug("GET %s: processing (attempt %d/%d)", url, i+1, self.httpConnRetries)
        if dest or returnResult:
          # Destination specified -- file (dest) or buffer (returnResult).
          # Use requests in stream mode
          resp = get(url, stream=True, verify=not self.insecure, timeout=self.httpTimeoutSec)
          cas_digest = None
          if redirect_base:
            # S3 only turns x-amz-website-redirect-location into a 301 when the
            # bucket is served as a website; on the REST endpoint the object is
            # returned as-is, so a store holding redirect stubs instead of bytes
            # hands us the stub. Follow it ourselves. Only the caller fetching
            # tarballs asks for this: symlink objects carry the same header, and
            # there we want the body, not what it points at.
            target = resp.headers.get("x-amz-website-redirect-location")
            if target:
              resp.close()
              # An ABSOLUTE target is used as-is. That is what lets the legacy
              # links live in one bucket while the CAS blobs live in another:
              # a relative "/cas/..." resolves against whatever store we are
              # reading from, which would be the wrong bucket. Relative targets
              # keep working exactly as before, so single-bucket stores and
              # everything written before this are unaffected.
              url = (quote(target, safe=":/") if target.startswith(("http://", "https://"))
                     else quote("/".join((redirect_base.rstrip("/"), target.lstrip("/"))),
                                safe=":/"))
              debug("Following store redirect to %s", url)
              resp = get(url, stream=True, verify=not self.insecure,
                         timeout=self.httpTimeoutSec)
              # A content-addressed target names its own digest: check against it.
              cas_digest = re.search(r"(?:^|/)cas/sha256/[0-9a-f]{2}/([0-9a-f]{64})$", target)
          if resp.status_code == 404:
            # Retrying will not bring it back. After a store redirect this is a
            # stub whose CAS blob is gone (an expired ephemeral artifact): not
            # available, so the package is rebuilt, as the reapi backend does.
            (warning if redirect_base else debug)("GET %s: not found", url)
            return None
          resp.raise_for_status()
          sha256 = hashlib.sha256()
          size = int(resp.headers.get("content-length", "-1"))
          downloaded = 0
          reportTime = time.time()
          result = []

          try:
            destFp = open(dest+".tmp", "wb") if dest else None
            for chunk in filter(bool, resp.iter_content(chunk_size=32768)):
              if destFp:
                destFp.write(chunk)
              if cas_digest:
                sha256.update(chunk)
              if returnResult:
                result.append(chunk)
              downloaded += len(chunk)
              if log and size != -1:
                now = time.time()
                if downloaded == size:
                  progress("[100%%] Download complete")
                elif now - reportTime > 1:
                  progress("[%.0f%%] downloaded...", 100 * downloaded / size)
                  reportTime = now
          finally:
            if destFp:
              destFp.close()

          if size not in (downloaded, -1):
            raise PartialDownloadError(downloaded, size)
          if cas_digest and sha256.hexdigest() != cas_digest.group(1):
            warning("GET %s: content does not match its sha256, ignoring it", url)
            if dest:
              os.unlink(dest+".tmp")
            return None
          if dest:
            os.rename(dest+".tmp", dest)  # we should not have errors here
          return b''.join(result) if returnResult else True
        else:
          # For CERN S3 we need to construct the JSON ourself...
          s3Request = re.match("https://s3.cern.ch/swift/v1[/]+([^/]*)/(.*)$", url)
          if s3Request:
            [bucket, prefix] = s3Request.groups()
            url = "https://s3.cern.ch/swift/v1/{}/?prefix={}".format(bucket, prefix.lstrip("/"))
            resp = get(url, verify=not self.insecure, timeout=self.httpTimeoutSec)
            if resp.status_code == 404:
              # No need to retry any further
              return None
            resp.raise_for_status()
            return [{"name": os.path.basename(x), "type": "file"}
                    for x in resp.text.split()]
          else:
            # No destination specified: JSON request
            resp = get(url, verify=not self.insecure, timeout=self.httpTimeoutSec)
            if resp.status_code == 404:
              # No need to retry any further
              return None
            resp.raise_for_status()
            return resp.json()
      except (RequestException,ValueError,PartialDownloadError) as e:
        if i == self.httpConnRetries-1:
          error("GET %s failed: %s", url, e)
        if dest:
          try:
            os.unlink(dest+".tmp")
          except Exception:
            pass
    return None

  def fetch_tarball(self, spec) -> None:
    # Check for any existing tarballs we can use instead of fetching new ones.
    for pkg_hash in spec["remote_hashes"]:
      try:
        have_tarballs = os.listdir(os.path.join(
          self.workdir, resolve_store_path(self.architecture, pkg_hash)))
      except OSError:  # store path not readable
        continue
      for tarball in have_tarballs:
        if re.match(r"^{package}-{version}-[0-9]+\.{arch}\.tar\.gz$".format(
            package=re.escape(spec["package"]),
            version=re.escape(spec["version"]),
            arch=re.escape(self.architecture),
        ), os.path.basename(tarball)):
          debug("Previously downloaded tarball for %s with hash %s, reusing",
                spec["package"], pkg_hash)
          return

    with requests.Session() as session:
      debug("Updating remote store for package %s; trying hashes %s",
            spec["package"], ", ".join(spec["remote_hashes"]))
      store_path = use_tarball = None
      # Find the first tarball that matches any possible hash and fetch it.
      for pkg_hash in spec["remote_hashes"]:
        store_path = resolve_store_path(self.architecture, pkg_hash)
        tarballs = self.getRetry(f"{self.remoteStore}/{store_path}/",
                                 session=session)
        if tarballs:
          use_tarball = tarballs[0]["name"]
          break

      if store_path is None or use_tarball is None:
        debug("Nothing fetched for %s (%s)", spec["package"],
              ", ".join(spec["remote_hashes"]))
        return

      os.makedirs(os.path.join(self.workdir, store_path), exist_ok=True)

      destPath = os.path.join(self.workdir, store_path, use_tarball)
      if not os.path.isfile(destPath):   # do not download twice
        progress = ProgressPrint("Downloading tarball for %s@%s" %
                                 (spec["package"], spec["version"]), min_interval=5.0)
        progress("[0%%] Starting download of %s", use_tarball)  # initialise progress bar
        self.getRetry("/".join((self.remoteStore, store_path, use_tarball)),
                      destPath, session=session, progress=progress,
                      redirect_base=self.remoteStore)
        progress.end("done")

  def fetch_symlinks(self, spec) -> None:
    links_path = resolve_links_path(self.architecture, spec["package"])
    os.makedirs(os.path.join(self.workdir, links_path), exist_ok=True)

    # If we already have a symlink we can use, don't update the list. This
    # speeds up rebuilds significantly.
    if any(f"/{pkg_hash[:2]}/{pkg_hash}/" in target
           for target in (os.readlink(os.path.join(self.workdir, links_path, link))
                          for link in os.listdir(os.path.join(self.workdir, links_path)))
           for pkg_hash in spec["remote_hashes"]):
      debug("Found symlink for %s@%s, not updating", spec["package"], spec["version"])
      return

    with requests.Session() as session:
      # Fetch manifest file with initial symlinks. This file is updated
      # regularly; we use it to avoid many small network requests.
      manifest = self.getRetry(f"{self.remoteStore}/{links_path}.manifest",
                               returnResult=True, session=session) or b""
      symlinks = {
        linkname.decode("utf-8"): target.decode("utf-8")
        for linkname, sep, target in (line.partition(b"\t")
                                      for line in manifest.splitlines())
        if sep and linkname and target
      }
      # Now add any remaining symlinks that aren't in the manifest yet. There
      # should always be relatively few of these, as the separate network
      # requests are a bit expensive.
      for link in self.getRetry(f"{self.remoteStore}/{links_path}/",
                                session=session):
        linkname = link["name"]
        if linkname in symlinks:
          # This symlink is already present in the manifest.
          continue
        if os.path.islink(os.path.join(self.workdir, links_path, linkname)):
          # We have this symlink locally. With local revisions, we won't produce
          # revisions that will conflict with remote revisions unless we upload
          # them anyway, so there's no need to redownload.
          continue
        # This symlink isn't in the manifest yet, and we don't have it locally,
        # so download it individually.
        symlinks[linkname] = \
            self.getRetry("/".join((self.remoteStore, links_path, linkname)),
                          returnResult=True, log=False, session=session) \
                .decode("utf-8").rstrip("\r\n")
    for linkname, target in symlinks.items():
      symlink("../../" + target.lstrip("./"),
              os.path.join(self.workdir, links_path, linkname))

  def upload_symlinks_and_tarball(self, spec) -> None:
    pass


class RsyncRemoteSync:
  """Helper class to sync package build directory using RSync."""

  def __init__(self, remoteStore, writeStore, architecture, workdir) -> None:
    self.remoteStore = re.sub("^ssh://", "", remoteStore)
    self.writeStore = re.sub("^ssh://", "", writeStore)
    self.architecture = architecture
    self.workdir = workdir

  def fetch_tarball(self, spec) -> None:
    info("Downloading tarball for %s@%s, if available", spec["package"], spec["version"])
    debug("Updating remote store for package %s with hashes %s", spec["package"],
          ", ".join(spec["remote_hashes"]))
    err = execute("""\
    for storePath in {storePaths}; do
      # Only get the first matching tarball. If there are multiple with the
      # same hash, we only need one and they should be interchangeable.
      if tars=$(rsync -s --list-only "{remoteStore}/$storePath/{pkg}-{ver}-*.{arch}.tar.gz" 2>/dev/null) &&
         # Strip away the metadata in rsync's file listing, leaving only the first filename.
         tar=$(echo "$tars" | sed -rn '1s#[- a-z0-9,/]* [0-9]{{2}}:[0-9]{{2}}:[0-9]{{2}} ##p') &&
         mkdir -p "{workDir}/$storePath" &&
         # If we already have a file with the same name, assume it's up to date
         # with the remote. In reality, we'll have unpacked, relocated and
         # repacked the tarball from the remote, so the file differs, but
         # there's no point in downloading the one from the remote again.
         rsync -vW --ignore-existing "{remoteStore}/$storePath/$tar" "{workDir}/$storePath/"
      then
        break
      fi
    done
    """.format(pkg=spec["package"], ver=spec["version"], arch=self.architecture,
               remoteStore=self.remoteStore,
               workDir=self.workdir,
               storePaths=" ".join(resolve_store_path(self.architecture, pkg_hash)
                                   for pkg_hash in spec["remote_hashes"])))
    dieOnError(err, "Unable to fetch tarball from specified store.")

  def fetch_symlinks(self, spec) -> None:
    links_path = resolve_links_path(self.architecture, spec["package"])
    os.makedirs(os.path.join(self.workdir, links_path), exist_ok=True)
    err = execute("rsync -rlvW --delete {remote_store}/{links_path}/ {workdir}/{links_path}/".format(
      remote_store=self.remoteStore,
      links_path=links_path,
      workdir=self.workdir,
    ))
    dieOnError(err, "Unable to fetch symlinks from specified store.")

  def upload_symlinks_and_tarball(self, spec) -> None:
    if not self.writeStore:
      return
    dieOnError(execute("""\
    set -e
    cd {workdir}
    tarball={package}-{version}-{revision}.{arch}.tar.gz
    rsync -avR --ignore-existing "{links_path}/$tarball" {remote}/
    for link_dir in dist dist-direct dist-runtime; do
      rsync -avR --ignore-existing "TARS/{arch}/$link_dir/{package}/{package}-{version}-{revision}/" {remote}/
    done
    rsync -avR --ignore-existing "{store_path}/$tarball" {remote}/
    """.format(
      workdir=self.workdir,
      remote=self.remoteStore,
      store_path=resolve_store_path(self.architecture, spec["hash"]),
      links_path=resolve_links_path(self.architecture, spec["package"]),
      arch=self.architecture,
      package=spec["package"],
      version=spec["version"],
      revision=spec["revision"],
    )), "Unable to upload tarball.")

class CVMFSRemoteSync:
  """ Sync packages build directory from CVMFS or similar
      FS based deployment. The tarball will be created on the fly with a single
      symlink to the remote store in it, so that unpacking really
      means unpacking the symlink to the wanted package.
  """

  def __init__(self, remoteStore, writeStore, architecture, workdir) -> None:
    self.remoteStore = re.sub("^cvmfs://", "", remoteStore)
    # We do not support uploading directly to CVMFS, for obvious
    # reasons.
    assert(writeStore is None)
    self.writeStore = None
    self.architecture = architecture
    self.workdir = workdir

  def fetch_tarball(self, spec) -> None:
    info("Downloading tarball for %s@%s-%s, if available", spec["package"], spec["version"], spec["revision"])
    # If we already have a tarball with any equivalent hash, don't check S3.
    for pkg_hash in spec["remote_hashes"] + spec["local_hashes"]:
      store_path = resolve_store_path(self.architecture, pkg_hash)
      pattern = os.path.join(self.workdir, store_path, "%s-*.tar.gz" % spec["package"])
      if glob.glob(pattern):
        info("Reusing existing tarball for %s@%s", spec["package"], pkg_hash)
        return
    info("Could not find prebuilt tarball for %s@%s-%s, will be rebuilt",
         spec["package"], spec["version"], spec["revision"])

  def fetch_symlinks(self, spec) -> None:
    # When using CVMFS, we create the symlinks grass by reading the .
    info("Fetching available build hashes for %s, from %s", spec["package"], self.remoteStore)
    links_path = resolve_links_path(self.architecture, spec["package"])
    os.makedirs(os.path.join(self.workdir, links_path), exist_ok=True)

    cvmfs_architecture = re.sub(r"slc(\d+)_x86-64", r"el\1-x86_64", self.architecture)
    err = execute("""\
    set -x
    # Exit without error in case we do not have any package published
    test -d "{remote_store}/{cvmfs_architecture}/Packages/{package}" || exit 0
    mkdir -p "{workDir}/{links_path}"
    for install_path in $(find "{remote_store}/{cvmfs_architecture}/Packages/{package}" -mindepth 1 -maxdepth 1 -type d); do
      full_version="${{install_path##*/}}"
      tarball={package}-$full_version.{architecture}.tar.gz
      # Apparently .build-hash and .meta.json track two different things
      pkg_hash=$(jq -r '.package.hash' <${{install_path}}/.meta.json || cat "${{install_path}}/.build-hash")
      if [ "X$pkg_hash" = X ]; then
        continue
      fi
      ln -sf ../../{architecture}/store/${{pkg_hash:0:2}}/$pkg_hash/$tarball "{workDir}/{links_path}/$tarball"
      # Create the dummy tarball, if it does not exists
      test -f "{workDir}/{architecture}/store/${{pkg_hash:0:2}}/$pkg_hash/$tarball" && continue
      mkdir -p "{workDir}/INSTALLROOT/$pkg_hash/{architecture}/{package}"
      find "{remote_store}/{cvmfs_architecture}/Packages/{package}/$full_version" -mindepth 1 -maxdepth 1 ! -name etc -exec ln -sf {{}} "{workDir}/INSTALLROOT/$pkg_hash/{architecture}/{package}/" \\;
      cp -fr "{remote_store}/{cvmfs_architecture}/Packages/{package}/$full_version/etc" "{workDir}/INSTALLROOT/$pkg_hash/{architecture}/{package}/etc"
      mkdir -p "{workDir}/TARS/{architecture}/store/${{pkg_hash:0:2}}/$pkg_hash"
      tar -C "{workDir}/INSTALLROOT/$pkg_hash" -czf "{workDir}/TARS/{architecture}/store/${{pkg_hash:0:2}}/$pkg_hash/$tarball" .
      rm -rf "{workDir}/INSTALLROOT/$pkg_hash"
    done
    """.format(
      workDir=self.workdir,
      architecture=self.architecture,
      cvmfs_architecture=cvmfs_architecture,
      package=spec["package"],
      remote_store=self.remoteStore,
      links_path=links_path,
    ))

  def upload_symlinks_and_tarball(self, spec) -> None:
    dieOnError(True, "CVMFS backend does not support uploading directly")

class S3RemoteSync:
  """Sync package build directory from and to S3 using s3cmd.

  s3cmd must be installed separately in order for this to work.
  """

  def __init__(self, remoteStore, writeStore, architecture, workdir) -> None:
    self.remoteStore = re.sub("^s3://", "", remoteStore)
    self.writeStore = re.sub("^s3://", "", writeStore)
    self.architecture = architecture
    self.workdir = workdir

  def fetch_tarball(self, spec) -> None:
    info("Downloading tarball for %s@%s, if available", spec["package"], spec["version"])
    debug("Updating remote store for package %s with hashes %s",
          spec["package"], ", ".join(spec["remote_hashes"]))
    err = execute("""\
    for storePath in {storePaths}; do
      # For the first store path that contains tarballs, fetch them, and skip
      # any possible later tarballs (we only need one).
      if [ -n "$(s3cmd ls -s -v --host s3.cern.ch --host-bucket {b}.s3.cern.ch \
                       "s3://{b}/$storePath/")" ]; then
        s3cmd --no-check-md5 sync -s -v --host s3.cern.ch --host-bucket {b}.s3.cern.ch \
              "s3://{b}/$storePath/" "{workDir}/$storePath/" 2>&1 || :
        # A store object can be a redirect stub -- a short file naming the blob
        # that holds the bytes -- instead of the tarball. s3cmd neither reports
        # nor follows x-amz-website-redirect-location, so tell the two apart by
        # content: a tarball starts with the gzip magic, a stub is a short path.
        for tarball in "{workDir}/$storePath"/*.tar.gz; do
          [ -f "$tarball" ] || continue
          [ "$(head -c2 "$tarball" | od -An -tx1 | tr -d ' \n')" = 1f8b ] && continue
          target=$(head -c 512 "$tarball" | tr -d ' \n')
          case "$target" in
            ?*/?*) s3cmd --no-check-md5 get -f -s -v --host s3.cern.ch \
                         --host-bucket {b}.s3.cern.ch \
                         "s3://{b}/${{target#/}}" "$tarball" 2>&1 || : ;;
          esac
        done
        break
      fi
    done
    """.format(
      workDir=self.workdir,
      b=self.remoteStore,
      storePaths=" ".join(resolve_store_path(self.architecture, pkg_hash)
                          for pkg_hash in spec["remote_hashes"]),
    ))
    dieOnError(err, "Unable to fetch tarball from specified store.")

  def fetch_symlinks(self, spec) -> None:
    err = execute("""\
    mkdir -p "{workDir}/{linksPath}"
    find "{workDir}/{linksPath}" -type l -delete
    curl -sL "https://s3.cern.ch/swift/v1/{b}/{linksPath}.manifest" |
      while IFS='\t' read -r symlink target; do
        ln -sf "../../${{target#../../}}" "{workDir}/{linksPath}/$symlink" || true
      done
    for x in $(curl -sL "https://s3.cern.ch/swift/v1/{b}/?prefix={linksPath}/"); do
      # Skip already existing symlinks -- these were from the manifest.
      # (We delete leftover symlinks from previous runs above.)
      [ -L "{workDir}/{linksPath}/$(basename "$x")" ] && continue
      ln -sf "$(curl -sL "https://s3.cern.ch/swift/v1/{b}/$x" | sed -r 's,^(\\.\\./\\.\\./)?,../../,')" \
         "{workDir}/{linksPath}/$(basename "$x")" || true
    done
    """.format(
      b=self.remoteStore,
      linksPath=resolve_links_path(self.architecture, spec["package"]),
      workDir=self.workdir,
    ))
    dieOnError(err, "Unable to fetch symlinks from specified store.")

  def upload_symlinks_and_tarball(self, spec) -> None:
    if not self.writeStore:
      return
    dieOnError(execute("""\
    set -e
    put () {{
      s3cmd put -s -v --host s3.cern.ch --host-bucket {bucket}.s3.cern.ch "$@" 2>&1
    }}
    tarball={package}-{version}-{revision}.{arch}.tar.gz
    cd {workdir}

    # First, upload "main" symlink, to reserve this revision number, in case
    # the below steps fail.
    readlink "{links_path}/$tarball" | sed 's|^\\.\\./\\.\\./||' |
      put - "s3://{bucket}/{links_path}/$tarball"

    # Then, upload dist symlink trees -- these must be in place before the main
    # tarball.
    find TARS/{arch}/{{dist,dist-direct,dist-runtime}}/{package}/{package}-{version}-{revision}/ \
         -type l | while read -r link; do
      hashedurl=$(readlink "$link" | sed 's|.*/\\.\\./TARS|TARS|')
      echo "$hashedurl" |
        put --skip-existing -q -P \\
            --add-header="x-amz-website-redirect-location:\
https://s3.cern.ch/swift/v1/{bucket}/$hashedurl" \\
            - "s3://{bucket}/$link" 2>&1
    done

    # Finally, upload the tarball.
    put "{store_path}/$tarball" s3://{bucket}/{store_path}/
    """.format(
      workdir=self.workdir,
      bucket=self.remoteStore,
      store_path=resolve_store_path(self.architecture, spec["hash"]),
      links_path=resolve_links_path(self.architecture, spec["package"]),
      arch=self.architecture,
      package=spec["package"],
      version=spec["version"],
      revision=spec["revision"],
    )), "Unable to upload tarball.")


class Boto3RemoteSync:
  """Sync package build directory from and to S3 using boto3.

  As boto3 doesn't support Python 2, this class can only be used under Python
  3. boto3 is only imported at __init__ time, so if this class is never
  instantiated, boto3 doesn't have to be installed.

  This class has the advantage over S3RemoteSync that it uses the same
  connection to S3 every time, while s3cmd must establish a new connection each
  time.
  """

  def __init__(self, remoteStore, writeStore, architecture, workdir) -> None:
    self.remoteStore = re.sub("^b3://", "", remoteStore)
    self.writeStore = re.sub("^b3://", "", writeStore)
    # Where the legacy TARS/<arch>/ tree goes. The same bucket as the artifacts
    # unless a subclass says otherwise: REAPIRemoteSync points it elsewhere so the
    # bytes can stay content-addressed while consumers that only know the old
    # layout keep resolving. Defined here because the publish path below writes
    # BOTH halves of that tree -- the store object and the symlinks -- and they
    # have to land together, or a client finds a symlink naming a store object
    # that is not in the bucket it is reading.
    self.legacyWriteStore = self.writeStore
    # Where the legacy tree is READ from. Must follow legacyWriteStore, not the
    # artifact store: a build that lists symlinks in one bucket and claims them
    # in another cannot see its own previous publications. That is not abstract
    # -- it made revision assignment blind, so a rebuild whose dependencies had
    # changed reassigned a revision that was already taken, and then died in
    # _link_is_ours claiming a link it had itself written the day before.
    self.legacyReadStore = self.remoteStore
    self.architecture = architecture
    self.workdir = workdir
    self.endpoint_url = "https://s3.cern.ch"
    self._s3_init()

  def _s3_init(self) -> None:
    # This is a separate method so that we can patch it out for unit tests.
    # Import boto3 here, so that if we don't use this remote store, we don't
    # have to install it in the first place.
    try:
      import boto3
      from botocore.config import Config
    except ImportError:
      error("boto3 must be installed to use %s", Boto3RemoteSync)
      sys.exit(1)

    # Generous timeouts + retries: large source-bundle uploads can move many MB
    # per multipart part through a re-signing proxy to CERN, which easily exceeds
    # botocore's default 60s read timeout; and transient stalls should retry the
    # part, not abort the whole snapshot.
    common = dict(connect_timeout=60, read_timeout=300,
                  retries={"max_attempts": 10, "mode": "adaptive"},
                  # Allow room for parallel migrate/build jobs sharing this client.
                  max_pool_connections=32)
    try:
      try:
        config = Config(request_checksum_calculation='WHEN_REQUIRED',
                        response_checksum_validation='WHEN_REQUIRED', **common)
      except TypeError:
        # Older boto3 versions don't support these parameters (<1.36.0)
        config = Config(**common)
      self.s3 = boto3.client("s3",
                             **({"config": config} if config else {}),
                             endpoint_url=self.endpoint_url,
                             aws_access_key_id=os.environ["AWS_ACCESS_KEY_ID"],
                             aws_secret_access_key=os.environ["AWS_SECRET_ACCESS_KEY"])
    except KeyError:
      error("you must pass the AWS_ACCESS_KEY_ID and AWS_SECRET_ACCESS_KEY env "
            "variables to aliBuild in order to use the S3 remote store")
      sys.exit(1)

    if self.writeStore:
      self._check_conditional_write_support()

  def _check_conditional_write_support(self):
    """Fail early if we cannot claim packages before uploading them.

    Only the client side is checkable: a store without conditional writes
    ignores If-None-Match rather than rejecting it.
    """
    try:
      supported = "IfNoneMatch" in self.s3.meta.service_model \
        .operation_model("PutObject").input_shape.members
    except Exception:      # pylint: disable=broad-except
      supported = False
    dieOnError(not supported,
               "your boto3/botocore is too old to publish to an S3 store: it "
               "cannot send If-None-Match, which aliBuild needs to claim a "
               "package before uploading it. Upgrade it (S3 conditional writes "
               "were added in August 2024) with: pip install -U boto3")

  def _link_is_ours(self, link_path, link_body):
    """Does the symlink on S3 point at the tarball we are about to write?

    False if it turned out not to exist. Dies if it belongs to a different
    build, which we have no way to arbitrate with.
    """
    from botocore.exceptions import ClientError
    try:
      remote_target = self.s3.get_object(
        Bucket=self.legacyWriteStore, Key=link_path)["Body"].read().decode("utf-8").strip()
    except ClientError as exc:
      # Gone since we looked. Anything else and we cannot tell whose it is.
      dieOnError(exc.response.get("Error", {}).get("Code")
                 not in ("404", "NoSuchKey"),
                 "%s exists on S3 but could not be read, so we cannot tell "
                 "whether this build owns it: %s" % (link_path, exc))
      return False
    dieOnError(remote_target != link_body,
               "%s already exists on S3 and points at %s, not %s: another build "
               "owns this package. Aborting rather than repointing it." %
               (link_path, remote_target, link_body))
    return True

  def _put_link(self, link_path, link_body):
    """Claim the symlink object, whose body is the store path it stands for.

    Conditional on the key not existing yet; False if somebody claimed it first.
    """
    from botocore.exceptions import ClientError
    try:
      self.s3.put_object(Bucket=self.legacyWriteStore, Key=link_path, IfNoneMatch="*",
                         Body=link_body.encode("utf-8"))
      return True
    except ClientError as exc:
      if exc.response.get("Error", {}).get("Code") == "PreconditionFailed" or \
         exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode") == 412:
        return False
      raise

  def _s3_listdir(self, dirname):
    """List keys of items under dirname in the read bucket."""
    pages = self.s3.get_paginator("list_objects_v2") \
                   .paginate(Bucket=self.legacyReadStore, Delimiter="/",
                             Prefix=dirname.rstrip("/") + "/")
    return (item["Key"] for pg in pages for item in pg.get("Contents", ()))

  def _s3_key_exists(self, key):
    """Return whether the given legacy-tree key exists already.

    Both callers pass a TARS/<arch>/ key -- the store object or the symlink -- so
    this looks in the legacy bucket, which is the artifact bucket unless a
    subclass moved it.
    """
    from botocore.exceptions import ClientError
    try:
      self.s3.head_object(Bucket=self.legacyWriteStore, Key=key)
    except ClientError as err:
      if err.response["Error"]["Code"] == "404":
        return False
      raise
    return True

  def fetch_tarball(self, spec):
    """Download a prebuilt tarball for spec from the remote store, if one exists.

    Returns ``(pkg_hash, local_path)`` for a tarball *freshly downloaded* in this
    call, or ``None`` if one was already present locally or none was found. The
    reapi backend uses the return value to verify only freshly fetched bytes."""
    debug("Updating remote store for package %s with hashes %s", spec["package"],
          ", ".join(spec["remote_hashes"]))

    # If we already have a tarball with any equivalent hash, don't check S3.
    for pkg_hash in spec["remote_hashes"]:
      store_path = resolve_store_path(self.architecture, pkg_hash)
      if glob.glob(os.path.join(self.workdir, store_path, "%s-*.tar.gz" % spec["package"])):
        debug("Reusing existing tarball for %s@%s", spec["package"], pkg_hash)
        return None

    for pkg_hash in spec["remote_hashes"]:
      store_path = resolve_store_path(self.architecture, pkg_hash)

      # We don't already have a tarball with the hash that we need, so download
      # the first existing one from the remote, if possible. (Downloading more
      # than one is a waste of time as they should be equivalent and we only
      # ever use one anyway.)
      for tarball in self._s3_listdir(store_path):
        debug("Fetching tarball %s", tarball)
        # Create containing directory locally. (exist_ok= is python3-specific.)
        os.makedirs(os.path.join(self.workdir, store_path), exist_ok=True)
        meta = self.s3.head_object(Bucket=self.legacyReadStore, Key=tarball)
        # A reapi:// store keeps the legacy store object as a website-redirect
        # stub pointing at the content-addressed CAS blob rather than the bytes
        # themselves (see REAPIRemoteSync._upload_tarball). Object GetObject does
        # not follow website redirects, so a plain download here would fetch the
        # ~50-byte stub. head_object surfaces the redirect target, so follow it to
        # the CAS blob (same bucket). We still save it under the legacy store path
        # and name, so the rest of the build finds the tarball where it expects.
        #
        # Which bucket holds the bytes follows the redirect, not the listing. A
        # stub points into the CAS bucket; WITHOUT one the legacy object IS the
        # tarball and still lives beside its link, in the legacy bucket. Reading
        # it from the CAS bucket 404s the moment the two are different -- as
        # they are for a ubuntu2204 tree whose tarballs were published by a
        # plain s3:// store, which writes bytes where reapi:// writes stubs.
        fetch_key = tarball
        fetch_bucket = self.legacyReadStore
        redirect = meta.get("WebsiteRedirectLocation")
        dest = os.path.join(self.workdir, store_path, os.path.basename(tarball))
        if redirect and redirect.startswith(("http://", "https://")):
          # An ABSOLUTE target: the store was written with --legacy-links-store,
          # so this tree and the CAS blobs are in different buckets and the stub
          # names the blob by its public URL. It is not a key in any bucket we
          # hold a client for -- stripping the slash and asking our own bucket
          # for "https:/..." 404s, and nothing above catches that -- so fetch it
          # over HTTP, as HttpRemoteSync does for the same stubs.
          if self._fetch_absolute_redirect(redirect, dest):
            return pkg_hash, dest
          continue
        if redirect:
          fetch_key = redirect.lstrip("/")
          fetch_bucket = self.remoteStore
          debug("Store object %s redirects to CAS blob %s; fetching that",
                tarball, fetch_key)
          meta = self.s3.head_object(Bucket=fetch_bucket, Key=fetch_key)
        total_size = int(meta.get("ContentLength", 0))
        debug("Downloading tarball for %s@%s: %s (%d MB)", spec["package"],
              spec["version"], tarball, total_size >> 20)
        # boto3 invokes Callback with the per-chunk *delta*, not the cumulative
        # total; byte_progress accumulates it (a raw delta looks stuck at 256 KB).
        self.s3.download_file(
          Bucket=fetch_bucket, Key=fetch_key, Filename=dest,
          Callback=byte_progress("download %s@%s" % (spec["package"], spec["version"]),
                                 total_size))
        return pkg_hash, dest

    debug("Remote has no tarballs for %s with hashes %s", spec["package"],
          ", ".join(spec["remote_hashes"]))
    return None

  def _is_dangling_stub(self, key):
    """Whether the legacy store object at key redirects to a blob that is gone.

    Only a definite "not found" counts. Anything else -- a plain tarball, a
    reachable blob, an error while checking -- returns False, because the
    caller then overwrites the store object, and doing that on a transient
    error would replace a good stub for nothing."""
    from botocore.exceptions import ClientError
    try:
      redirect = self.s3.head_object(Bucket=self.legacyWriteStore,
                                     Key=key).get("WebsiteRedirectLocation")
    except ClientError:
      return False        # not there at all, or unreadable: not ours to judge
    if not isinstance(redirect, str) or not redirect:
      return False        # a plain tarball
    try:
      if redirect.startswith(("http://", "https://")):
        resp = requests.head(redirect, timeout=15, allow_redirects=True)
        return resp.status_code == 404
      # Relative: the blob is in the bucket we write artifacts to (the CAS
      # bucket for reapi://, the one bucket for a single-bucket store).
      self.s3.head_object(Bucket=self.writeStore, Key=redirect.lstrip("/"))
      return False
    except ClientError as err:
      return err.response["Error"]["Code"] in ("404", "NoSuchKey")
    except RequestException as err:
      debug("Could not check %s's redirect target: %s", key, err)
      return False

  def _fetch_absolute_redirect(self, url, dest):
    """Download the blob an absolute store redirect names to dest, over HTTP.

    A content-addressed target names its own digest, so the bytes are checked
    against it. Returns False, leaving nothing at dest, when the blob is gone
    (an expired ephemeral artifact) or does not match: the package is then not
    available and gets rebuilt, which is what the HTTP and reapi backends do."""
    debug("Store object redirects to %s; fetching it over HTTP", url)
    # Always verified: --insecure is about the store endpoint we write through
    # (a loopback proxy, say), never about the public CAS URL a stub names.
    http = HttpRemoteSync(remoteStore=url, architecture=self.architecture,
                          workdir=self.workdir, insecure=False)
    if not http.getRetry(url, dest=dest):
      return False
    cas_digest = re.search(r"(?:^|/)cas/sha256/[0-9a-f]{2}/([0-9a-f]{64})$", url)
    if cas_digest:
      sha256 = hashlib.sha256()
      with open(dest, "rb") as tarball:
        for chunk in iter(lambda: tarball.read(1 << 20), b""):
          sha256.update(chunk)
      if sha256.hexdigest() != cas_digest.group(1):
        warning("GET %s: content does not match its sha256, ignoring it", url)
        os.unlink(dest)
        return False
    return True

  def fetch_symlinks(self, spec) -> None:
    from botocore.exceptions import ClientError
    links_path = resolve_links_path(self.architecture, spec["package"])
    os.makedirs(os.path.join(self.workdir, links_path), exist_ok=True)

    # Remove existing symlinks: we'll fetch the ones from the remote next.
    parent = os.path.join(self.workdir, links_path)
    for fname in os.listdir(parent):
      path = os.path.join(parent, fname)
      if os.path.islink(path):
        os.unlink(path)

    # Fetch symlink manifest and create local symlinks to match.
    debug("Fetching symlink manifest")
    n_symlinks = 0
    try:
      manifest = self.s3.get_object(Bucket=self.legacyReadStore, Key=links_path + ".manifest")
    except ClientError as exc:
      debug("Could not fetch manifest: %s", exc)
    else:
      for line in manifest["Body"].iter_lines():
        link_name, has_sep, target = line.rstrip(b"\n").partition(b"\t")
        if not has_sep:
          debug("Ignoring malformed line in manifest: %r", line)
          continue
        if not target.startswith(b"../../"):
          target = b"../../" + target
        target = os.fsdecode(target)
        link_path = os.path.join(self.workdir, links_path, os.fsdecode(link_name))
        symlink(target, link_path)
        n_symlinks += 1
      debug("Got %d entries in manifest", n_symlinks)

    # Create remote symlinks that aren't in the manifest yet.
    debug("Looking for symlinks not in manifest")
    for link_key in self._s3_listdir(links_path):
      link_path = os.path.join(self.workdir, link_key)
      if os.path.islink(link_path):
        continue
      debug("Fetching leftover symlink %s", link_key)
      resp = self.s3.get_object(Bucket=self.legacyReadStore, Key=link_key)
      target = os.fsdecode(resp["Body"].read()).rstrip("\n")
      if not target.startswith("../../"):
        target = "../../" + target
      symlink(target, link_path)

  def upload_symlinks_and_tarball(self, spec) -> None:
    if not self.writeStore:
      return

    dist_symlinks = {}
    for link_dir in ("dist", "dist-direct", "dist-runtime"):
      link_dir = "TARS/{arch}/{link_dir}/{package}/{package}-{version}-{revision}" \
        .format(arch=self.architecture, link_dir=link_dir, **spec)

      debug("Comparing dist symlinks against S3 from %s", link_dir)

      symlinks = []
      for fname in os.listdir(os.path.join(self.workdir, link_dir)):
        link_key = os.path.join(link_dir, fname)
        path = os.path.join(self.workdir, link_key)
        if os.path.islink(path):
          hash_path = re.sub(r"^(\.\./)*", "", os.readlink(path))
          symlinks.append((link_key, hash_path))

      # To make sure there are no conflicts, see if anything already exists in
      # our symlink directory.
      symlinks_existing = frozenset(self._s3_listdir(link_dir))

      # If all the symlinks we would upload already exist, skip uploading. We
      # probably just downloaded a prebuilt package earlier, and it already has
      # symlinks available.
      if all(link_key in symlinks_existing for link_key, _ in symlinks):
        debug("All %s symlinks already exist on S3, skipping upload", link_dir)
        continue

      # Leftovers of a publish that died among these. Who owns the revision
      # is decided by the package symlink claim below: foreign builds die
      # there before writing anything, so rewriting is safe.
      if symlinks_existing:
        warning("%s is incomplete on S3; rewriting it.", link_dir)

      dist_symlinks[link_dir] = symlinks

    tarball = "{package}-{version}-{revision}.{architecture}.tar.gz" \
      .format(architecture=self.architecture, **spec)
    tar_path = os.path.join(resolve_store_path(self.architecture, spec["hash"]),
                            tarball)
    link_path = os.path.join(resolve_links_path(self.architecture, spec["package"]),
                             tarball)
    tar_exists = self._s3_key_exists(tar_path)
    if tar_exists and self._is_dangling_stub(tar_path):
      # The store object is a reapi redirect stub whose CAS blob has expired.
      # It "exists", but no reader can get a tarball out of it, so treat it as
      # missing: otherwise every later build of this hash fails to fetch it,
      # rebuilds, and then skips the upload because the stub is still there.
      # The link stays: it names this hash, so the ownership check below
      # accepts it, and the upload replaces the stub with real bytes.
      warning("%s is a redirect stub whose blob is gone; replacing it.", tar_path)
      tar_exists = False
    link_exists = self._s3_key_exists(link_path)
    if tar_exists and link_exists:
      debug("%s exists on S3 already, not uploading", tarball)
      return
    local_link = os.path.join(self.workdir, link_path)
    if os.path.islink(local_link):
      link_body = os.readlink(local_link).lstrip("./")
    else:
      # The tarball is in the local store but its link was never made: it was
      # fetched from a store where the link had not been published, so
      # fetch_symlinks had nothing to copy. Write the link rather than failing
      # on a state we can repair -- and before the ownership check below, which
      # would otherwise report a missing local file as a remote conflict.
      # A link body is the store path relative to TARS/, i.e.
      # "<arch>/store/xx/<hash>/<tarball>" -- that is what os.readlink(...)
      # .lstrip("./") yields for a link the build created, and fetch_symlinks
      # prepends "../../" to it.
      link_body = tar_path[len("TARS/"):] if tar_path.startswith("TARS/") else tar_path
      os.makedirs(os.path.dirname(local_link), exist_ok=True)
      symlink("../../" + link_body, local_link)
    if tar_exists or link_exists:
      # Half a publish: a previous run died between the two writes, or
      # something else is uploading this package right now.
      if link_exists:
        link_exists = self._link_is_ours(link_path, link_body)
      warning("%s was published only partially (%s is missing); completing it.",
              tarball, tar_path if link_exists else link_path)

    debug("Uploading tarball and symlinks for %s %s-%s (%s) to S3",
          spec["package"], spec["version"], spec["revision"], spec["hash"])

    # Claim the package before uploading it, so a parallel upload fails here
    # rather than overwriting us.
    if link_exists:
      debug("%s already points at our tarball", link_path)
    elif not self._put_link(link_path, link_body):
      # Somebody claimed it first. Dies unless they build the same hash.
      dieOnError(not self._link_is_ours(link_path, link_body),
                 "%s was created and then deleted while we were claiming it; "
                 "refusing to publish a tarball with no symlink." % link_path)
      # They may have died mid-publish, so check rather than assume they will
      # finish; duplicating a live uploader's work is harmless.
      if self._s3_key_exists(tar_path):
        debug("%s was published by a concurrent build of the same hash", tarball)
        return
      warning("%s was claimed by a concurrent build of the same hash, which has "
              "not uploaded the tarball; uploading ours.", link_path)

    # Second, upload dist symlinks. The publisher takes the tarball appearing
    # under store/ as its signal to publish and reads runtime dependencies from
    # dist-runtime/, where an incomplete listing means deps silently missing.
    start_time = time.time()
    total_symlinks = 0

    # Limit concurrency to avoid overwhelming S3 with too many simultaneous requests
    max_workers = min(32, (len(dist_symlinks) * 10) or 1)

    def _upload_single_symlink(link_key, hash_path):
      self.s3.put_object(Bucket=self.legacyWriteStore,
                         Key=link_key,
                         Body=os.fsencode(hash_path),
                         ACL="public-read",
                         WebsiteRedirectLocation=hash_path)
      return link_key

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
      future_to_info = {}
      for link_dir, symlinks in dist_symlinks.items():
        for link_key, hash_path in symlinks:
          future = executor.submit(_upload_single_symlink, link_key, hash_path)
          future_to_info[future] = (link_dir, link_key)
          total_symlinks += 1

      dir_counts = {link_dir: 0 for link_dir in dist_symlinks.keys()}
      for future in as_completed(future_to_info):
        link_dir, link_key = future_to_info[future]
        try:
          future.result()
          dir_counts[link_dir] += 1
        except Exception as e:
          error("Failed to upload symlink %s: %s", link_key, e)
          raise

      for link_dir, count in dir_counts.items():
        if count > 0:
          debug("Uploaded %d dist symlinks to S3 from %s", count, link_dir)

    end_time = time.time()
    debug("Uploaded %d dist symlinks in %.2f seconds",
          total_symlinks, end_time - start_time)

    if not tar_exists:
      self._upload_tarball(spec, tar_path)

  def _upload_tarball(self, spec, tar_path) -> None:
    """Upload the tarball bytes to the remote store under tar_path.

    Factored out so that REAPIRemoteSync can store the bytes content-addressed
    in a CAS and write an Action Cache entry instead.
    """
    self.s3.upload_file(Bucket=self.writeStore, Key=tar_path,
                        Filename=os.path.join(self.workdir, tar_path))
