import os
import sys
import json
import shutil
import stat
import unittest
import tempfile
from contextlib import redirect_stdout, redirect_stderr
from importlib.metadata import version
from io import StringIO
from pathlib import Path

# Add project root to sys.path to allow imports
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import sem_ctx.config as config_module
import sem_ctx.cache as cache_module
from sem_ctx.config import (
    resolve_target_dir,
    set_default_target_dir,
    ConfigError,
    ContextDirectoryNotResolvedError,
)
from sem_ctx.cache import load_cache, save_cache, clear_cache, get_cache_file_path, CACHE_SCHEMA_VERSION
from sem_ctx.core import (
    scan_markdown_files,
    incremental_update_index,
    get_snippet,
    split_into_chunks,
    search_index,
    search_directory,
    template_hits,
    rebuild_index,
    CHUNK_MAX_CHARS,
    CHUNK_MAX_TOKENS,
)
from sem_ctx.creation import build_template_context, infer_target_dir, list_sibling_markdown_files, _rerank_score
from sem_ctx.protocol import BEGIN_MARKER, END_MARKER, install_protocol, load_protocol_text
import sem_ctx.core as core_module
import sem_ctx.embeddings as emb_module
import sem_ctx
from sem_ctx.cli import main
from sem_ctx.embeddings import semantic_search
from sem_ctx.atomic import atomic_write_bytes
from unittest import mock

# Keyword-presence stub: each text becomes a vector that is 1.0 for every keyword it contains.
STUB_KEYWORDS = ("apple", "banana", "needle", "work item", "meeting")


def keyword_embeddings(texts):
    return [[1.0 if kw in text.lower() else 0.0 for kw in STUB_KEYWORDS] + [0.01] for text in texts]

def word_count(text):
    """Stub token counter: one token per whitespace-separated word."""
    return len(text.split())


class TestSemCtx(unittest.TestCase):
    def setUp(self):
        # Create a temporary directory for the target directory
        self.test_dir = Path(tempfile.mkdtemp())

        # Save original environment and working directory to restore later
        self.original_env = dict(os.environ)
        self.original_cwd = Path.cwd()

        # Isolate config resolution from the host machine so tests are hermetic:
        # 1. Point the global config at a throwaway location inside test_dir.
        # 2. Run from an empty cwd so stray .env / .sem-ctx.json can't leak in.
        # 3. Drop any real SEM_CTX_DIR from the environment.
        self._isolated_cwd = Path(tempfile.mkdtemp())
        self._isolated_global_config = self.test_dir / "_global_config.json"
        self._original_get_global_config_path = config_module.get_global_config_path
        self._original_get_cache_dir = cache_module.get_cache_dir
        config_module.get_global_config_path = lambda: self._isolated_global_config
        cache_module.get_cache_dir = lambda: self.test_dir / "_cache"
        os.environ.pop("SEM_CTX_DIR", None)
        os.chdir(self._isolated_cwd)

    def tearDown(self):
        # Restore working directory before removing temp dirs
        os.chdir(self.original_cwd)

        # Clean up cache files generated for self.test_dir
        clear_cache(self.test_dir)

        # Restore patched config/cache paths
        config_module.get_global_config_path = self._original_get_global_config_path
        cache_module.get_cache_dir = self._original_get_cache_dir

        # Clean up temporary directories
        shutil.rmtree(self.test_dir, ignore_errors=True)
        shutil.rmtree(self._isolated_cwd, ignore_errors=True)

        # Restore environment variables
        os.environ.clear()
        os.environ.update(self.original_env)

    def write_markdown(self, rel_path: str, content: str) -> Path:
        file_path = self.test_dir / rel_path
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(content, encoding="utf-8", newline="\n")
        return file_path

    def test_version_flag_prints_installed_package_version(self):
        expected_version = version("sem-ctx")
        output = StringIO()
        original_argv = sys.argv
        try:
            sys.argv = ["sem-ctx", "--version"]
            with redirect_stdout(output):
                with self.assertRaises(SystemExit) as exit_info:
                    main()
        finally:
            sys.argv = original_argv

        self.assertEqual(exit_info.exception.code, 0)
        self.assertEqual(output.getvalue(), f"sem-ctx {expected_version}\n")
        self.assertEqual(sem_ctx.__version__, expected_version)

    def test_scan_markdown_files(self):
        # Create nested directories and files
        self.write_markdown("file1.md", "# Heading 1")
        self.write_markdown("sub/file2.md", "# Heading 2")
        self.write_markdown("sub/deep/file3.md", "# Heading 3")
        self.write_markdown("sub/.hidden/file4.md", "# Hidden")
        text_path = self.test_dir / "file5.txt"
        text_path.write_text("Not a markdown file", encoding="utf-8")
        
        # Verify scanning only returns non-hidden markdown files
        scanned = scan_markdown_files(self.test_dir)
        rel_scanned = sorted([str(p.relative_to(self.test_dir.resolve()).as_posix()) for p in scanned])
        
        self.assertEqual(
            rel_scanned, 
            ["file1.md", "sub/deep/file3.md", "sub/file2.md"]
        )

    def test_cache_operations(self):
        # Initialize some cache data
        cache_data = load_cache(self.test_dir)
        self.assertEqual(cache_data["target_dir"], str(self.test_dir.resolve()))
        self.assertEqual(cache_data["files"], {})
        
        # Save cache
        cache_data["files"]["note.md"] = {"mtime": 123.0, "hash": "h1", "embedding": [0.1, 0.2]}
        save_cache(self.test_dir, cache_data)
        
        # Reload cache and verify it persisted
        reloaded = load_cache(self.test_dir)
        self.assertEqual(reloaded["files"]["note.md"]["hash"], "h1")
        self.assertEqual(reloaded["files"]["note.md"]["embedding"], [0.1, 0.2])
        
        # Clear cache and verify it resets
        self.assertTrue(clear_cache(self.test_dir))
        cleared = load_cache(self.test_dir)
        self.assertEqual(cleared["files"], {})

    def test_resolve_target_dir_hierarchy(self):
        # 1. CLI arg priority
        resolved = resolve_target_dir(str(self.test_dir))
        self.assertEqual(resolved.resolve(), self.test_dir.resolve())

        # 2. Env variable priority
        os.environ["SEM_CTX_DIR"] = str(self.test_dir)
        resolved = resolve_target_dir(None)
        self.assertEqual(resolved.resolve(), self.test_dir.resolve())
        
        # Cleanup env
        del os.environ["SEM_CTX_DIR"]
        
        # 3. Failing resolution
        with self.assertRaises(ContextDirectoryNotResolvedError):
            resolve_target_dir(None)

    def test_resolve_target_dir_global_config(self):
        # set-default writes to the (isolated) global config, and resolution
        # should then fall through to it when nothing else is configured.
        set_default_target_dir(str(self.test_dir))
        resolved = resolve_target_dir(None)
        self.assertEqual(resolved.resolve(), self.test_dir.resolve())

    def test_semantic_search_ranking(self):
        # Orthogonal/opposite unit vectors with a clear ranking.
        doc_embeddings = {
            "match.md": [[1.0, 0.0, 0.0]],
            "orthogonal.md": [[0.0, 1.0, 0.0]],
            "opposite.md": [[-1.0, 0.0, 0.0]],
            "zero.md": [[0.0, 0.0, 0.0]],
        }
        # semantic_search calls generate_embeddings via the embeddings module,
        # so patch it there for the query vector.
        emb_original = emb_module.generate_embeddings
        emb_module.generate_embeddings = lambda texts: [[1.0, 0.0, 0.0]]
        self.addCleanup(setattr, emb_module, "generate_embeddings", emb_original)

        results = semantic_search("anything", doc_embeddings, top_k=2)
        self.assertEqual(len(results), 2)
        # Best match first, then orthogonal (score 0) ahead of the opposite (-1).
        self.assertEqual(results[0][0], "match.md")
        self.assertAlmostEqual(results[0][1], 1.0, places=5)
        self.assertEqual(results[0][2], 0)

        # A zero-norm document must score 0.0 rather than NaN.
        all_results = {path: score for path, score, _ in semantic_search("anything", doc_embeddings, top_k=None)}
        self.assertAlmostEqual(all_results["zero.md"], 0.0, places=5)

        # top_k < 1 returns nothing.
        self.assertEqual(semantic_search("anything", doc_embeddings, top_k=0), [])

    def test_semantic_search_scores_document_by_best_chunk(self):
        doc_embeddings = {
            "multi.md": [[0.0, 1.0], [1.0, 0.0]],
            "single.md": [[0.5, 0.5]],
        }
        emb_original = emb_module.generate_embeddings
        emb_module.generate_embeddings = lambda texts: [[1.0, 0.0]]
        self.addCleanup(setattr, emb_module, "generate_embeddings", emb_original)

        results = semantic_search("anything", doc_embeddings, top_k=None)

        # multi.md is scored by its second chunk, which matches the query exactly.
        self.assertEqual(results[0][0], "multi.md")
        self.assertAlmostEqual(results[0][1], 1.0, places=5)
        self.assertEqual(results[0][2], 1)

    def test_get_snippet_extraction(self):
        text = "This is a simple markdown document that supports local semantic search queries about auth tokens."
        file_path = self.write_markdown("auth_notes.md", text)
        
        # Searching for 'auth' should find it and return a snippet containing 'auth tokens'
        snippet = get_snippet(file_path, "auth tokens", max_len=60)
        self.assertIn("auth tokens", snippet.lower())
        
        # Non-matching query should return the start of the file
        snippet_fallback = get_snippet(file_path, "something completely missing", max_len=20)
        self.assertTrue(snippet_fallback.startswith("This is a simple"))

    def test_get_snippet_missing_file_returns_empty_and_warns(self):
        missing = self.test_dir / "gone.md"

        err = StringIO()
        with redirect_stderr(err):
            snippet = get_snippet(missing, "anything")

        self.assertEqual(snippet, "")
        self.assertIn("could not read", err.getvalue())
        self.assertIn("gone.md", err.getvalue())

    def test_incremental_update_index_logic(self):
        original_generate_embeddings = core_module.generate_embeddings
        core_module.generate_embeddings = lambda texts: [[0.0] * 384 for _ in texts]
        self.addCleanup(setattr, core_module, "generate_embeddings", original_generate_embeddings)
        original_count_tokens = core_module.count_tokens
        core_module.count_tokens = word_count
        self.addCleanup(setattr, core_module, "count_tokens", original_count_tokens)

        # Create initial notes
        self.write_markdown("apple.md", "Apples are delicious red or green fruits.")
        
        cache_data = load_cache(self.test_dir)
        cache_data, _ = incremental_update_index(self.test_dir, cache_data)

        self.assertIn("apple.md", cache_data["files"])
        self.assertEqual(cache_data["files"]["apple.md"]["size"], (self.test_dir / "apple.md").stat().st_size)
        self.assertEqual(len(cache_data["files"]["apple.md"]["chunks"]), 1)
        self.assertEqual(len(cache_data["files"]["apple.md"]["chunks"][0]["embedding"]), 384) # BAAI/bge-small-en embedding dimension is 384

        # Capture initial apple hash
        apple_hash = cache_data["files"]["apple.md"]["hash"]

        # Modify file and re-run incremental index
        self.write_markdown("apple.md", "Apples can also be baked into warm delicious pies.")
        cache_data, _ = incremental_update_index(self.test_dir, cache_data)

        # Verify the hash has changed
        self.assertNotEqual(cache_data["files"]["apple.md"]["hash"], apple_hash)

        # Add another file
        self.write_markdown("banana.md", "Bananas are nutritious long yellow fruits.")
        cache_data, _ = incremental_update_index(self.test_dir, cache_data)

        self.assertIn("apple.md", cache_data["files"])
        self.assertIn("banana.md", cache_data["files"])

        # Delete banana file and verify incremental cleanup
        (self.test_dir / "banana.md").unlink()
        cache_data, _ = incremental_update_index(self.test_dir, cache_data)
        
        self.assertIn("apple.md", cache_data["files"])
        self.assertNotIn("banana.md", cache_data["files"])

    def test_build_template_context_prefers_template_and_includes_siblings(self):
        template = self.write_markdown(
            "work-items/work-item-template.md",
            "# Work Item\n\n## Context\n\n## Acceptance Criteria\n",
        )
        self.write_markdown("work-items/fix-login.md", "# Fix Login\n")
        self.write_markdown("work-items/refactor-cache.md", "# Refactor Cache\n")
        self.write_markdown("work-items/archive/old-work-item-template.md", "# Old Template\n")

        context = build_template_context(
            self.test_dir,
            "work item",
            [
                {"rel_path": "work-items/fix-login.md", "score": 0.84, "start": 0, "end": 10},
                {"rel_path": "work-items/work-item-template.md", "score": 0.72, "start": 0, "end": 10},
                {"rel_path": "work-items/archive/old-work-item-template.md", "score": 0.9, "start": 0, "end": 10},
            ],
            limit=3,
        )

        self.assertEqual(Path(context["template_path"]), template.resolve())
        self.assertEqual(Path(context["target_dir"]), (self.test_dir / "work-items").resolve())
        self.assertIn("Acceptance Criteria", context["template"])
        self.assertEqual(context["candidates"][0]["relative_path"], "work-items/work-item-template.md")
        self.assertIn("path looks like a template", context["candidates"][0]["reasons"])
        self.assertEqual(
            sorted(item["name"] for item in context["nearby_files"]),
            ["fix-login.md", "refactor-cache.md"],
        )
        self.assertEqual(
            context["naming_notes"],
            "Nearby files mostly use lowercase kebab-case markdown filenames.",
        )

    def test_build_template_context_unreadable_template_keeps_path_without_text(self):
        template = self.write_markdown("work-items/work-item-template.md", "# Work Item\n")
        hits = [{"rel_path": "work-items/work-item-template.md", "score": 0.9, "start": 0, "end": 10}]
        original_read_text = Path.read_text

        def read_text_denied_for_template(path_self, *args, **kwargs):
            if path_self.name == template.name:
                raise PermissionError("denied")
            return original_read_text(path_self, *args, **kwargs)

        with mock.patch.object(Path, "read_text", read_text_denied_for_template):
            context = build_template_context(self.test_dir, "work item", hits, limit=3)

        # The template is still found and reported. Only its text is missing.
        self.assertEqual(Path(context["template_path"]), template.resolve())
        self.assertIsNone(context["template"])

    def test_list_sibling_markdown_files_unlistable_folder_returns_empty(self):
        template = self.write_markdown("work-items/work-item-template.md", "# Work Item\n")

        with mock.patch.object(Path, "iterdir", side_effect=PermissionError("denied")):
            siblings = list_sibling_markdown_files(template.parent, template)

        self.assertEqual(siblings, [])

    def test_infer_target_dir_uses_parent_of_templates_folder(self):
        self.write_markdown("templates/decision-note.md", "# Decision Note\n")

        target_dir, reason = infer_target_dir(self.test_dir, "templates/decision-note.md")

        self.assertEqual(target_dir, self.test_dir.resolve())
        self.assertIn("template folder", reason)

    def test_build_template_context_handles_no_candidates(self):
        context = build_template_context(self.test_dir, "meeting note", [], limit=3)

        self.assertIsNone(context["template_path"])
        self.assertEqual(context["candidates"], [])
        self.assertEqual(context["nearby_files"], [])
        self.assertEqual(
            context["naming_notes"],
            "No nearby markdown files found to infer naming conventions.",
        )

    def test_install_protocol_creates_agents_file(self):
        agents_path = self.test_dir / "AGENTS.md"

        written_path, created = install_protocol(
            str(agents_path),
            protocol_text="# Protocol\n\nUse `sem-ctx search`.",
        )

        self.assertTrue(created)
        self.assertEqual(written_path, agents_path.resolve())
        content = agents_path.read_text(encoding="utf-8")
        self.assertIn(BEGIN_MARKER, content)
        self.assertIn("# Protocol", content)
        self.assertIn(END_MARKER, content)

    def test_install_protocol_replaces_existing_block(self):
        agents_path = self.test_dir / "AGENTS.md"
        agents_path.write_text(
            "# Project Agents\n\n"
            f"{BEGIN_MARKER}\nold protocol\n{END_MARKER}\n\n"
            "Keep this footer.\n",
            encoding="utf-8",
        )

        written_path, created = install_protocol(
            str(agents_path),
            protocol_text="# New Protocol\n",
        )

        self.assertFalse(created)
        self.assertEqual(written_path, agents_path.resolve())
        content = agents_path.read_text(encoding="utf-8")
        self.assertIn("# Project Agents", content)
        self.assertIn("# New Protocol", content)
        self.assertIn("Keep this footer.", content)
        self.assertNotIn("old protocol", content)
        self.assertEqual(content.count(BEGIN_MARKER), 1)
        self.assertEqual(content.count(END_MARKER), 1)

    # --- Helpers for in-process CLI and indexing tests ---

    def stub_embeddings(self):
        """Replaces the model with keyword_embeddings in both indexing and query paths."""
        for module in (core_module, emb_module):
            original = module.generate_embeddings
            module.generate_embeddings = keyword_embeddings
            self.addCleanup(setattr, module, "generate_embeddings", original)
        # Chunking takes its token counts from the model tokenizer. Stub it so tests never load the model.
        original_count = core_module.count_tokens
        core_module.count_tokens = word_count
        self.addCleanup(setattr, core_module, "count_tokens", original_count)

    def run_cli(self, *argv):
        """Runs sem_ctx.cli.main in-process and returns (exit code, stdout, stderr)."""
        out, err = StringIO(), StringIO()
        original_argv = sys.argv
        sys.argv = ["sem-ctx", *argv]
        code = 0
        try:
            with redirect_stdout(out), redirect_stderr(err):
                try:
                    main()
                except SystemExit as exit_info:
                    if isinstance(exit_info.code, int):
                        code = exit_info.code
                    elif exit_info.code is not None:
                        code = 1
        finally:
            sys.argv = original_argv
        return code, out.getvalue(), err.getvalue()

    # --- Configuration precedence (TD-001, TD-008) ---

    def test_dotenv_is_read_from_working_directory_without_touching_environ(self):
        (self._isolated_cwd / ".env").write_text(f"SEM_CTX_DIR={self.test_dir}\n", encoding="utf-8")

        resolved = resolve_target_dir(None)

        self.assertEqual(resolved.resolve(), self.test_dir.resolve())
        self.assertNotIn("SEM_CTX_DIR", os.environ)

    def test_parent_dotenv_is_not_searched(self):
        child = self._isolated_cwd / "child"
        child.mkdir()
        (self._isolated_cwd / ".env").write_text(f"SEM_CTX_DIR={self.test_dir}\n", encoding="utf-8")
        os.chdir(child)

        with self.assertRaises(ContextDirectoryNotResolvedError):
            resolve_target_dir(None)

    def test_sem_ctx_json_takes_precedence_over_dotenv(self):
        other = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, other, True)
        (self._isolated_cwd / ".env").write_text(f"SEM_CTX_DIR={other}\n", encoding="utf-8")
        (self._isolated_cwd / ".sem-ctx.json").write_text(
            json.dumps({"SEM_CTX_DIR": str(self.test_dir)}), encoding="utf-8"
        )

        self.assertEqual(resolve_target_dir(None).resolve(), self.test_dir.resolve())

    def test_malformed_local_json_falls_through_to_dotenv(self):
        (self._isolated_cwd / ".sem-ctx.json").write_text("{not json", encoding="utf-8")
        (self._isolated_cwd / ".env").write_text(f"SEM_CTX_DIR={self.test_dir}\n", encoding="utf-8")

        with redirect_stderr(StringIO()):
            resolved = resolve_target_dir(None)

        self.assertEqual(resolved.resolve(), self.test_dir.resolve())

    # --- set-default safety (TD-009) ---

    def test_set_default_refuses_to_overwrite_malformed_global_config(self):
        self._isolated_global_config.write_text("{broken", encoding="utf-8")

        with self.assertRaises(ConfigError):
            set_default_target_dir(str(self.test_dir))

        self.assertEqual(self._isolated_global_config.read_text(encoding="utf-8"), "{broken")

    def test_set_default_keeps_other_global_config_keys(self):
        self._isolated_global_config.write_text(json.dumps({"other": 1}), encoding="utf-8")

        set_default_target_dir(str(self.test_dir))

        data = json.loads(self._isolated_global_config.read_text(encoding="utf-8"))
        self.assertEqual(data["other"], 1)
        self.assertEqual(data["default_dir"], str(self.test_dir.resolve()))

    @unittest.skipIf(os.name == "nt", "symlinks need extra privileges on Windows")
    def test_set_default_through_symlink_updates_target_and_keeps_link(self):
        # The write goes to the resolved config file. The link is not replaced.
        real_config = self.test_dir / "real" / "config.json"
        real_config.parent.mkdir()
        real_config.write_text(json.dumps({"default_dir": "/old", "other": 1}), encoding="utf-8")
        link = self.test_dir / "config-link.json"
        link.symlink_to(real_config)
        self._isolated_global_config = link

        set_default_target_dir(str(self.test_dir))

        self.assertTrue(link.is_symlink())
        self.assertEqual(link.resolve(), real_config.resolve())
        data = json.loads(real_config.read_text(encoding="utf-8"))
        self.assertEqual(data["default_dir"], str(self.test_dir.resolve()))
        self.assertEqual(data["other"], 1)

    def test_cli_set_default_bad_path_exits_with_message_not_traceback(self):
        code, _, err = self.run_cli("set-default", str(self.test_dir / "missing"))

        self.assertEqual(code, 1)
        self.assertIn("does not exist", err)
        self.assertNotIn("Traceback", err)

    def test_cli_set_default_success_writes_global_config(self):
        code, _, _ = self.run_cli("set-default", str(self.test_dir))

        self.assertEqual(code, 0)
        data = json.loads(self._isolated_global_config.read_text(encoding="utf-8"))
        self.assertEqual(data["default_dir"], str(self.test_dir.resolve()))

    def test_cli_unexpected_exception_prints_traceback_and_exits_1(self):
        # An internal failure is not a user error, so the traceback must be shown.
        with mock.patch("sem_ctx.cli._run", side_effect=RuntimeError("boom")):
            code, _, err = self.run_cli("set-default", str(self.test_dir))

        self.assertEqual(code, 1)
        self.assertIn("Traceback", err)
        self.assertIn("boom", err)

    # --- Indexing robustness (TD-002) ---

    def test_broken_symlink_is_skipped_during_indexing(self):
        self.stub_embeddings()
        self.write_markdown("apple.md", "Apples are red.")
        try:
            os.symlink(self.test_dir / "missing-target.md", self.test_dir / "broken.md")
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not supported on this platform")

        cache_data, _ = incremental_update_index(self.test_dir, load_cache(self.test_dir))

        self.assertIn("apple.md", cache_data["files"])
        self.assertNotIn("broken.md", cache_data["files"])

    def test_unreadable_file_drops_stale_cache_entry(self):
        self.stub_embeddings()
        self.write_markdown("note.md", "Apples are red.")
        cache_data, _ = incremental_update_index(self.test_dir, load_cache(self.test_dir))
        self.assertIn("note.md", cache_data["files"])

        self.write_markdown("note.md", "Bananas are long and yellow.")  # size changes, so it is re-hashed
        original_hash = core_module.compute_file_hash

        def unreadable(_path):
            raise PermissionError("denied")

        core_module.compute_file_hash = unreadable
        self.addCleanup(setattr, core_module, "compute_file_hash", original_hash)

        with redirect_stderr(StringIO()):
            cache_data, changed = incremental_update_index(self.test_dir, cache_data)

        self.assertNotIn("note.md", cache_data["files"])
        self.assertTrue(changed)

    # --- Chunking and search (TD-003) ---

    def test_split_into_chunks_keeps_short_text_whole(self):
        self.assertEqual(split_into_chunks("short note", word_count), [(0, 10)])
        self.assertEqual(split_into_chunks("", word_count), [(0, 0)])

    def test_split_into_chunks_bounds_long_sections(self):
        long_text = "word " * 1000

        spans = split_into_chunks(long_text, word_count)

        self.assertGreater(len(spans), 1)
        self.assertEqual(spans[0][0], 0)
        self.assertEqual(spans[-1][1], len(long_text))
        for start, end in spans:
            self.assertLessEqual(end - start, CHUNK_MAX_CHARS)
            self.assertLessEqual(word_count(long_text[start:end]), CHUNK_MAX_TOKENS)

    def test_split_into_chunks_limits_tokens_as_counted_not_characters(self):
        # Each character counts as two tokens, so spans must be half as long as the budget in characters.
        content = "ab" * 200

        spans = split_into_chunks(content, lambda text: 2 * len(text), max_tokens=20)

        self.assertGreater(len(spans), 1)
        for start, end in spans:
            self.assertLessEqual(2 * (end - start), 20)

    def test_split_into_chunks_counts_prefix_against_budget(self):
        content = "word " * 100
        prefix = "File: a.md\n\n"  # two words

        spans = split_into_chunks(content, word_count, max_tokens=10, prefix=prefix)

        self.assertGreater(len(spans), 1)
        for start, end in spans:
            self.assertLessEqual(word_count(prefix + content[start:end]), 10)

    @unittest.skipUnless(
        os.environ.get("SEM_CTX_REAL_MODEL_TESTS") == "1",
        "set SEM_CTX_REAL_MODEL_TESTS=1 to check chunks against the real bge-small tokenizer",
    )
    def test_chunks_fit_model_window_with_real_tokenizer(self):
        # Code, CJK, Hangul (about 1.9 tokens per character) and symbols all break a character cap.
        samples = [
            "x=[a[i]*b(j)+c{k}];\n" * 600,
            "漢字仮名交じり文の例文です。\n" * 300,
            "한국어 문장 테스트입니다 " * 200,
            "!?#$%^&*()[]{}<>|\\/~`@" * 200,
            "The quick brown fox jumps over the lazy dog.\n\n" * 400,
        ]
        prefix = "File: " + "nested/" * 15 + "note.md\n\n"

        # fastembed's tokenizer truncates at 512, so encode() can never report more than 512.
        # Count on a copy with truncation off, so an overflowing chunk shows up as a count above 512.
        from tokenizers import Tokenizer

        untruncated = Tokenizer.from_str(emb_module.get_tokenizer().to_str())
        untruncated.no_truncation()

        def count_untruncated(text):
            # Special tokens included, as the model sees the text.
            return len(untruncated.encode(text).ids)

        # Guard: the counter must be able to exceed the window, or the check below proves nothing.
        self.assertGreater(count_untruncated("x=[a[i]*b(j)+c{k}];\n" * 2000), 512)

        for content in samples:
            for start, end in split_into_chunks(content, emb_module.count_tokens, prefix=prefix):
                self.assertLessEqual(count_untruncated(prefix + content[start:end]), 512)

    def test_split_into_chunks_starts_new_chunk_at_headings(self):
        content = "# One\nalpha\n\n## Two\nbeta\n"

        spans = split_into_chunks(content, word_count)

        self.assertEqual([content[start:end].split("\n")[0] for start, end in spans], ["# One", "## Two"])

    def test_relevant_text_near_end_of_long_file_is_found(self):
        self.stub_embeddings()
        filler = "Lorem ipsum dolor sit amet consectetur. " * 120
        self.write_markdown("long.md", filler + "The needle is here at the end.")
        self.write_markdown("short.md", "Nothing relevant in this note.")
        cache_data, _ = incremental_update_index(self.test_dir, load_cache(self.test_dir))
        self.assertGreater(len(cache_data["files"]["long.md"]["chunks"]), 1)

        hits = search_index(cache_data, "needle", top_k=2)

        self.assertEqual(hits[0]["rel_path"], "long.md")
        snippet = get_snippet(self.test_dir / "long.md", "needle", start=hits[0]["start"], end=hits[0]["end"])
        self.assertIn("needle", snippet)

    # --- Cache schema and model (TD-006) ---

    def test_cache_from_other_model_or_schema_is_discarded(self):
        cache_data = load_cache(self.test_dir)
        cache_data["files"]["note.md"] = {"mtime": 1.0, "size": 1, "hash": "h", "chunks": []}
        save_cache(self.test_dir, cache_data)
        cache_file = get_cache_file_path(self.test_dir)
        stored = json.loads(cache_file.read_text(encoding="utf-8"))
        self.assertEqual(stored["schema_version"], CACHE_SCHEMA_VERSION)

        stored["model"] = "some/other-model"
        cache_file.write_text(json.dumps(stored), encoding="utf-8")
        self.assertEqual(load_cache(self.test_dir)["files"], {})

        stored["model"] = sem_ctx.embeddings.MODEL_NAME
        stored["schema_version"] = CACHE_SCHEMA_VERSION - 1
        cache_file.write_text(json.dumps(stored), encoding="utf-8")
        self.assertEqual(load_cache(self.test_dir)["files"], {})

    def test_reindex_failure_keeps_previous_cache(self):
        self.stub_embeddings()
        self.write_markdown("apple.md", "Apples are red.")
        code, _, _ = self.run_cli("--dir", str(self.test_dir), "reindex")
        self.assertEqual(code, 0)
        self.assertEqual(set(load_cache(self.test_dir)["files"]), {"apple.md"})

        def broken(_texts):
            raise RuntimeError("model unavailable")

        core_module.generate_embeddings = broken
        self.addCleanup(setattr, core_module, "generate_embeddings", keyword_embeddings)
        self.write_markdown("banana.md", "Bananas are yellow.")

        code, _, err = self.run_cli("--dir", str(self.test_dir), "reindex")

        self.assertEqual(code, 1)
        self.assertIn("model unavailable", err)
        self.assertEqual(set(load_cache(self.test_dir)["files"]), {"apple.md"})

    # --- Template matching (TD-004, TD-012) ---

    def test_template_ranking_uses_whole_path_tokens(self):
        def reasons(rel_path, query="work item"):
            return _rerank_score(query, rel_path, 0.5)[1]

        self.assertIn("path looks like a template", reasons("scaffold/work-item.md"))
        self.assertNotIn("path looks archived or completed", reasons("scaffold/work-item.md"))
        self.assertNotIn("path looks archived or completed", reasons("gold/work-item.md"))
        self.assertNotIn("path looks archived or completed", reasons("folder/work-item.md"))
        self.assertNotIn("path looks archived or completed", reasons("abandoned/work-item.md"))
        self.assertNotIn("path looks like a template", reasons("network/notes.md"))
        self.assertIn("path looks archived or completed", reasons("work-items/archive/work-item.md"))
        self.assertNotIn("path matches requested kind", reasons("items/notes.md", query="it"))

    def test_ordinary_notes_are_not_returned_as_templates(self):
        self.write_markdown("notes/apple.md", "# Apple\n")
        hits = [{"rel_path": "notes/apple.md", "score": 0.99, "start": 0, "end": 8}]

        context = build_template_context(self.test_dir, "work item", hits, limit=3)

        self.assertIsNone(context["template_path"])
        self.assertEqual(context["candidates"], [])

    def test_template_outside_semantic_top_results_can_win(self):
        self.write_markdown("notes/apple.md", "# Apple\n")
        self.write_markdown("templates/meeting-note.md", "# Meeting\n")
        hits = [
            {"rel_path": "notes/apple.md", "score": 0.99, "start": 0, "end": 8},
            {"rel_path": "templates/meeting-note.md", "score": 0.1, "start": 0, "end": 10},
        ]

        context = build_template_context(self.test_dir, "meeting note", hits, limit=1)

        self.assertEqual(context["template_relative_path"], "templates/meeting-note.md")

    def test_cli_template_text_and_json_share_exit_status(self):
        self.stub_embeddings()
        self.write_markdown("notes/apple.md", "Apple note.\n")
        self.write_markdown("notes/banana.md", "Banana note.\n")

        code, out, _ = self.run_cli("--dir", str(self.test_dir), "template", "banana note", "--json")
        self.assertEqual(code, 1)
        self.assertIsNone(json.loads(out)["template_path"])

        code, out, _ = self.run_cli("--dir", str(self.test_dir), "template", "banana note")
        self.assertEqual(code, 1)
        self.assertIn("No template candidates found", out)

    def test_cli_template_finds_marked_template(self):
        self.stub_embeddings()
        self.write_markdown("work-items/work-item-template.md", "# Work Item\n\n## Acceptance Criteria\n")
        self.write_markdown("work-items/fix-login.md", "# Fix login\n")

        code, out, _ = self.run_cli("--dir", str(self.test_dir), "template", "work item", "--json")

        self.assertEqual(code, 0)
        context = json.loads(out)
        self.assertEqual(context["template_relative_path"], "work-items/work-item-template.md")
        self.assertEqual(Path(context["target_dir"]).name, "work-items")

    # --- CLI output contract (TD-008) ---

    def test_cli_search_json_contract(self):
        self.stub_embeddings()
        self.write_markdown("apple.md", "Apples are red and crunchy.")
        self.write_markdown("banana.md", "Bananas are long and yellow.")

        code, out, _ = self.run_cli("--dir", str(self.test_dir), "search", "apple", "--json", "-n", "1")

        self.assertEqual(code, 0)
        results = json.loads(out)
        self.assertEqual(len(results), 1)
        self.assertEqual(set(results[0]), {"path", "score", "snippet"})
        self.assertEqual(Path(results[0]["path"]).name, "apple.md")

    def test_search_directory_returns_display_results(self):
        self.stub_embeddings()
        self.write_markdown("apple.md", "Apples are red.")

        results = search_directory(self.test_dir, "apple", top_k=1)

        self.assertEqual(len(results), 1)
        self.assertEqual(set(results[0]), {"path", "score", "snippet"})
        self.assertEqual(Path(results[0]["path"]).name, "apple.md")

    def test_search_directory_and_template_hits_are_empty_without_files(self):
        self.stub_embeddings()

        self.assertEqual(search_directory(self.test_dir, "apple"), [])
        self.assertEqual(template_hits(self.test_dir, "work item"), [])

    def test_template_hits_rank_every_indexed_file(self):
        self.stub_embeddings()
        self.write_markdown("notes/apple.md", "Apples are red.")
        self.write_markdown("templates/meeting-note.md", "Meeting template.")

        hits = template_hits(self.test_dir, "meeting note")

        self.assertEqual({hit["rel_path"] for hit in hits}, {"notes/apple.md", "templates/meeting-note.md"})

    def test_cli_search_on_empty_directory(self):
        self.stub_embeddings()

        code, out, _ = self.run_cli("--dir", str(self.test_dir), "search", "apple", "--json")

        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), [])

    # --- Agent protocol (TD-005, TD-007) ---

    def test_install_protocol_refuses_orphan_marker_without_writing(self):
        agents_path = self.test_dir / "AGENTS.md"
        original = f"# Agents\n\n{BEGIN_MARKER}\nkeep me\n\nMore text.\n"
        agents_path.write_text(original, encoding="utf-8")

        with self.assertRaises(ValueError):
            install_protocol(str(agents_path), protocol_text="# New\n")

        self.assertEqual(agents_path.read_text(encoding="utf-8"), original)

    def test_install_protocol_is_idempotent_and_keeps_surrounding_text(self):
        agents_path = self.test_dir / "AGENTS.md"
        agents_path.write_text("# Head\n\nBody.\n", encoding="utf-8")

        install_protocol(str(agents_path), protocol_text="# P\n")
        first = agents_path.read_text(encoding="utf-8")
        install_protocol(str(agents_path), protocol_text="# P\n")

        self.assertEqual(agents_path.read_text(encoding="utf-8"), first)
        self.assertTrue(first.startswith("# Head\n\nBody.\n"))

    def test_install_protocol_keeps_trailing_whitespace_of_existing_text(self):
        agents_path = self.test_dir / "AGENTS.md"
        original = "# Head  \n\nBody.   \n\n\n"
        agents_path.write_text(original, encoding="utf-8")

        install_protocol(str(agents_path), protocol_text="# P\n")

        self.assertTrue(agents_path.read_text(encoding="utf-8").startswith(original))

    def test_install_protocol_adds_blank_line_after_text_without_final_newline(self):
        agents_path = self.test_dir / "AGENTS.md"
        agents_path.write_text("Body.", encoding="utf-8")

        install_protocol(str(agents_path), protocol_text="# P\n")

        self.assertTrue(agents_path.read_text(encoding="utf-8").startswith("Body.\n\n" + BEGIN_MARKER))

    def test_install_protocol_rejects_invalid_utf8_without_rewriting(self):
        agents_path = self.test_dir / "AGENTS.md"
        raw = b"# Notes\n\xff\xfe bad bytes\n"
        agents_path.write_bytes(raw)

        with self.assertRaises(ValueError):
            install_protocol(str(agents_path), protocol_text="# P\n")

        self.assertEqual(agents_path.read_bytes(), raw)

    def test_install_protocol_preserves_crlf_line_endings(self):
        agents_path = self.test_dir / "AGENTS.md"
        agents_path.write_bytes(b"# Head\r\n\r\nBody.\r\n")

        install_protocol(str(agents_path), protocol_text="# P\n")

        data = agents_path.read_bytes()
        self.assertTrue(data.startswith(b"# Head\r\n\r\nBody.\r\n"))
        self.assertEqual(data.replace(b"\r\n", b"").count(b"\n"), 0)

    @unittest.skipIf(os.name == "nt", "strips a fake O_BINARY before the real os.open; the CRLF install test covers the real flag on Windows")
    def test_atomic_write_bytes_opens_temp_file_in_binary_mode(self):
        # O_BINARY exists only on Windows. Give it a fake bit here and strip that bit before the real os.open.
        fake_binary_flag = 0x40000000
        real_open = os.open
        seen_flags = []

        def recording_open(path, flags, mode=0o777):
            seen_flags.append(flags)
            return real_open(path, flags & ~fake_binary_flag, mode)

        target = self.test_dir / "note.txt"
        with mock.patch.object(os, "O_BINARY", fake_binary_flag, create=True), \
                mock.patch.object(os, "open", side_effect=recording_open):
            atomic_write_bytes(target, b"a\nb\n")

        self.assertEqual(len(seen_flags), 1)
        self.assertTrue(seen_flags[0] & fake_binary_flag)
        self.assertEqual(target.read_bytes(), b"a\nb\n")

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_install_protocol_keeps_existing_file_mode(self):
        agents_path = self.test_dir / "AGENTS.md"
        agents_path.write_text("# Head\n", encoding="utf-8")
        os.chmod(agents_path, 0o644)

        install_protocol(str(agents_path), protocol_text="# P\n")

        self.assertEqual(stat.S_IMODE(agents_path.stat().st_mode), 0o644)

    @unittest.skipIf(os.name == "nt", "POSIX permission bits")
    def test_install_protocol_new_file_uses_umask_mode(self):
        agents_path = self.test_dir / "AGENTS.md"
        previous_umask = os.umask(0o022)
        self.addCleanup(os.umask, previous_umask)

        install_protocol(str(agents_path), protocol_text="# P\n")

        self.assertEqual(stat.S_IMODE(agents_path.stat().st_mode), 0o644)

    @unittest.skipIf(os.name == "nt", "symlinks need extra privileges on Windows")
    def test_install_protocol_through_symlink_updates_target_and_keeps_link(self):
        # The write goes to the resolved target. The link itself is left as it was.
        target = self.test_dir / "CLAUDE.md"
        target.write_text("# Claude\n", encoding="utf-8")
        os.chmod(target, 0o640)
        link = self.test_dir / "AGENTS.md"
        link.symlink_to(target.name)

        written_path, _ = install_protocol(str(link), protocol_text="# P\n")

        self.assertTrue(link.is_symlink())
        self.assertEqual(written_path, target.resolve())
        self.assertIn(BEGIN_MARKER, target.read_text(encoding="utf-8"))
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)

    def test_cli_install_protocol_creates_then_updates(self):
        agents_path = self.test_dir / "AGENTS.md"

        code, out, _ = self.run_cli("install-protocol", str(agents_path))

        self.assertEqual(code, 0)
        self.assertIn("created", out)
        self.assertIn(BEGIN_MARKER, agents_path.read_text(encoding="utf-8"))

        code, out, _ = self.run_cli("install-protocol", str(agents_path))

        self.assertEqual(code, 0)
        self.assertIn("updated", out)
        self.assertEqual(agents_path.read_text(encoding="utf-8").count(BEGIN_MARKER), 1)

    def test_cli_install_protocol_orphan_marker_exits_1_without_writing(self):
        agents_path = self.test_dir / "AGENTS.md"
        original = f"# Agents\n\n{BEGIN_MARKER}\nkeep me\n"
        agents_path.write_text(original, encoding="utf-8")

        code, _, err = self.run_cli("install-protocol", str(agents_path))

        self.assertEqual(code, 1)
        self.assertIn("markers", err)
        self.assertNotIn("Traceback", err)
        self.assertEqual(agents_path.read_text(encoding="utf-8"), original)

    def test_default_protocol_loads_from_package(self):
        agents_path = self.test_dir / "AGENTS.md"

        install_protocol(str(agents_path))

        self.assertIn("Semantic Context Agent Protocol", load_protocol_text())
        self.assertIn("Semantic Context Agent Protocol", agents_path.read_text(encoding="utf-8"))

if __name__ == "__main__":
    unittest.main()
