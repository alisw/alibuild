import os
import shutil
import tempfile
import unittest
from alibuild_helpers.utilities import parseRecipe, getRecipeReader, parseDefaults, readDefaults
from alibuild_helpers.utilities import FileReader, GitReader
from alibuild_helpers.utilities import validateDefaults
from collections import OrderedDict

TEST1="""package: foo
version: bar
---
"""

TEST_BROKEN_1 = "broken"
TEST_BROKEN_2 = "---"
TEST_BROKEN_3 = """gfooo:
   - :
---
"""
TEST_BROKEN_4 = """broken
---
"""

TEST_BROKEN_5 = """tag: foo
---
"""

TEST_BROKEN_6 = """tag: "foo
---
"""

ERROR_MSG_3 = """Unable to parse test_broken_3.sh
while parsing a block mapping
expected <block end>, but found ':'
  in "<unicode string>", line 2, column 6:
       - :
         ^"""

ERROR_MSG_4 = """Malformed header for test_broken_4.sh
Not a YAML key / value."""

ERROR_MSG_5 = """Malformed header for test_broken_5.sh
Missing package field in header."""

ERROR_MSG_6 = """Unable to parse test_broken_6.sh
while scanning a quoted scalar
  in "<unicode string>", line 1, column 6:
    tag: "foo
         ^
found unexpected end of stream
  in "<unicode string>", line 2, column 1:
    
    ^"""

class Recoder:
  def __init__(self) -> None:
    self.buffer = ""
  def __call__(self, s, *a) -> None:
    self.buffer += s % a

class BufferReader:
  def __init__(self, filename, recipe) -> None:
    self.url = filename
    self.buffer = recipe
  def __call__(self):
    if type(self.buffer) == bytes:
      return self.buffer.decode()
    else:
      return self.buffer

class TestRecipes(unittest.TestCase):
  def test_recipes(self) -> None:
    err, meta, body = parseRecipe(BufferReader("test1.sh", TEST1))
    self.assertEqual(err, None)
    self.assertEqual(meta["package"], "foo")
    self.assertEqual(meta["version"],  "bar")
    err, meta, body = parseRecipe(BufferReader("test_broken_1.sh", TEST_BROKEN_1))
    self.assertEqual(err,  "Unable to parse test_broken_1.sh. Header missing.")
    err, meta, body = parseRecipe(BufferReader("test_broken_2.sh", TEST_BROKEN_2))
    self.assertEqual(err, "Malformed header for test_broken_2.sh\nEmpty recipe.")
    self.assertTrue(not meta and not body)
    err, meta, body = parseRecipe(BufferReader("test_broken_3.sh", TEST_BROKEN_3))
    self.assertEqual(err.encode("ascii"), ERROR_MSG_3.encode("ascii"))
    self.assertEqual(meta, None)
    self.assertEqual(body.strip(), "")
    err, meta, body = parseRecipe(BufferReader("test_broken_4.sh", TEST_BROKEN_4))
    self.assertEqual(err, ERROR_MSG_4)
    err, meta, body = parseRecipe(BufferReader("test_broken_5.sh", TEST_BROKEN_5))
    self.assertEqual(err, ERROR_MSG_5)
    err, meta, body = parseRecipe(BufferReader("test_broken_6.sh", TEST_BROKEN_6))
    self.assertEqual(err.strip(), ERROR_MSG_6.strip())

  def test_getRecipeReader(self) -> None:
    f = getRecipeReader("foo")
    self.assertEqual(type(f), FileReader)
    f = getRecipeReader("dist:foo@master")
    self.assertEqual(type(f), FileReader)
    f = getRecipeReader("dist:foo@master", "alidist")
    self.assertEqual(type(f), GitReader)

  def test_parseDefaults(self) -> None:
    disable = ["bar"]
    err, overrides, taps = parseDefaults(disable,
                                        lambda: ({ "disable": "foo",
                                                   "overrides": OrderedDict({"ROOT@master": {"requires": "GCC"}})},
                                                 ""),
                                        Recoder())
    self.assertEqual(disable, ["bar", "foo"])
    self.assertEqual(overrides, {'defaults-release': {}, 'root': {'requires': 'GCC'}})
    self.assertEqual(taps, {'root': 'dist:ROOT@master'})

  def test_validateDefault(self) -> None:
    ok, out, validDefaults = validateDefaults({"something": True}, "release")
    self.assertEqual(ok, True)
    ok, out, validDefaults = validateDefaults({"package": "foo","valid_defaults": ["o2", "o2-dataflow"]}, "release")
    self.assertEqual(ok, False)
    self.assertEqual(out, 'Cannot compile foo with `release\' default. Valid defaults are\n - o2\n - o2-dataflow')
    ok, out, validDefaults = validateDefaults({"package": "foo","valid_defaults": ["o2", "o2-dataflow"]}, "o2")
    self.assertEqual(ok, True)
    ok, out, validDefaults = validateDefaults({"package": "foo","valid_defaults": "o2-dataflow"}, "o2")
    self.assertEqual(ok, False)
    self.assertEqual(validDefaults, ["o2-dataflow"])
    ok, out, validDefaults = validateDefaults({"package": "foo","valid_defaults": "o2"}, "o2")
    self.assertEqual(ok, True)
    ok, out, validDefaults = validateDefaults({"package": "foo","valid_defaults": 1}, "o2")
    self.assertEqual(ok, False)
    self.assertEqual(out, 'valid_defaults needs to be a string or a list of strings. Found [1].')
    ok, out, validDefaults = validateDefaults({"package": "foo", "valid_defaults": {}}, "o2")
    self.assertEqual(ok, False)
    self.assertEqual(out, 'valid_defaults needs to be a string or a list of strings. Found [{}].')


DEFAULTS_O2 = """package: defaults-o2
version: v1
env:
  CXXSTD: '20'
  MACOSX_DEPLOYMENT_TARGET: '14.0'
disable:
  - mesos
---
# body
"""

DEFAULTS_O2_ARCH_ENV = """package: defaults-o2
version: v1
env:
  CXXSTD: '20'
  MACOSX_DEPLOYMENT_TARGET: '14.0'
arch_env:
  "osx.*":
    MACOSX_DEPLOYMENT_TARGET: '26.0'
  "osx_arm64":
    ARM_ONLY: '1'
disable:
  - mesos
---
# body
"""


class TestReadDefaults(unittest.TestCase):
  def setUp(self) -> None:
    self.dir = tempfile.mkdtemp()
    self.addCleanup(shutil.rmtree, self.dir)

  def write(self, name, text) -> None:
    with open(os.path.join(self.dir, name), "w") as f:
      f.write(text)

  def read(self, arch):
    meta, body = readDefaults(self.dir, "o2", self.fail, arch)
    return meta, body

  def test_arch_env_applies_only_where_the_regex_matches(self) -> None:
    self.write("defaults-o2.sh", DEFAULTS_O2_ARCH_ENV)
    meta, _ = self.read("osx_arm64")
    self.assertEqual(meta["env"], OrderedDict([("CXXSTD", "20"),
                                               ("MACOSX_DEPLOYMENT_TARGET", "26.0"),
                                               ("ARM_ONLY", "1")]))
    meta, _ = self.read("osx_x86-64")
    self.assertEqual(meta["env"]["MACOSX_DEPLOYMENT_TARGET"], "26.0")
    self.assertNotIn("ARM_ONLY", meta["env"])

  def test_arch_env_leaves_other_architectures_as_they_were(self) -> None:
    # What makes it safe to add: the Linux defaults-release spec is the one it
    # was without arch_env, so no Linux hash changes (the header is not hashed).
    self.write("defaults-o2.sh", DEFAULTS_O2)
    before, _ = self.read("slc9_x86-64")
    _, overrides_before, _ = parseDefaults([], lambda: (before, ""), Recoder())
    self.write("defaults-o2.sh", DEFAULTS_O2_ARCH_ENV)
    after, _ = self.read("slc9_x86-64")
    _, overrides_after, _ = parseDefaults([], lambda: (after, ""), Recoder())
    self.assertEqual(overrides_after["defaults-release"],
                     overrides_before["defaults-release"])
    self.assertEqual(after["env"]["MACOSX_DEPLOYMENT_TARGET"], "14.0")

  def test_arch_env_must_be_a_mapping_of_mappings(self) -> None:
    self.write("defaults-o2.sh", DEFAULTS_O2.replace(
      "disable:", "arch_env:\n  osx.*: '26.0'\ndisable:"))
    errors = []
    with self.assertRaises(SystemExit):
      readDefaults(self.dir, "o2", errors.append, "osx_arm64")
    self.assertIn("arch_env", errors[0])

  def test_architecture_defaults_file_is_read(self) -> None:
    # It used to parse defaults-o2.sh a second time instead, and then fail
    # merging its "disable" list with AttributeError.
    self.write("defaults-o2.sh", DEFAULTS_O2)
    self.write("defaults-osx_arm64.sh", """package: defaults-osx_arm64
version: v1
env:
  MACOSX_DEPLOYMENT_TARGET: '26.0'
disable:
  - Vc
---
# arch body
""")
    meta, body = self.read("osx_arm64")
    self.assertEqual(meta["env"]["MACOSX_DEPLOYMENT_TARGET"], "26.0")
    self.assertEqual(meta["env"]["CXXSTD"], "20")
    self.assertEqual(meta["disable"], ["mesos", "Vc"])
    self.assertIn("# arch body", body)
    meta, body = self.read("slc9_x86-64")
    self.assertEqual(meta["env"]["MACOSX_DEPLOYMENT_TARGET"], "14.0")
    self.assertEqual(meta["disable"], ["mesos"])
    self.assertNotIn("# arch body", body)

  def test_architecture_defaults_file_wins_over_arch_env(self) -> None:
    self.write("defaults-o2.sh", DEFAULTS_O2_ARCH_ENV)
    self.write("defaults-osx_arm64.sh", """package: defaults-osx_arm64
version: v1
env:
  MACOSX_DEPLOYMENT_TARGET: '15.0'
---
""")
    meta, _ = self.read("osx_arm64")
    self.assertEqual(meta["env"]["MACOSX_DEPLOYMENT_TARGET"], "15.0")


if __name__ == '__main__':
    unittest.main()

