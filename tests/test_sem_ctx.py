import os
import sys
import json
import shutil
import stat
import unittest
import tempfile
from contextlib import redirect_stdout, redirect_stderr
import subprocess
from importlib import resources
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
from sem_ctx.creation import (
    build_template_context,
    infer_target_dir,
    list_sibling_markdown_files,
    _rerank_score,
    _tokens,
)
from sem_ctx.agents import (
    SKILL_NAME,
    SKILLS_PACKAGE,
    AgentSetupError,
    build_skills_command,
    install_agents,
    resolve_npx_command,
    run_skills_installer,
)
from sem_ctx.protocol import (
    BEGIN_MARKER,
    END_MARKER,
    commit_protocol_update,
    install_protocol,
    load_protocol_text,
    prepare_protocol_update,
)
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

    def test_cache_written_as_compact_json_and_indented_still_loads(self):
        cache_data = load_cache(self.test_dir)
        cache_data["files"]["café.md"] = {
            "mtime": 123.0,
            "size": 10,
            "hash": "h1",
            "chunks": [{"start": 0, "end": 10, "embedding": [0.1, 0.2]}],
        }
        save_cache(self.test_dir, cache_data)

        cache_file = get_cache_file_path(self.test_dir)
        raw = cache_file.read_text(encoding="utf-8")
        self.assertNotIn("\n", raw)
        self.assertNotIn(", ", raw)
        self.assertNotIn(": ", raw)
        self.assertIn("café.md", raw)

        reloaded = load_cache(self.test_dir)
        self.assertEqual(reloaded, cache_data)

        # Legacy indent-2 cache files must still load without rebuild.
        cache_file.write_text(json.dumps(cache_data, indent=2, ensure_ascii=False), encoding="utf-8")
        self.assertIn("\n", cache_file.read_text(encoding="utf-8"))
        self.assertEqual(load_cache(self.test_dir), cache_data)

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

    def test_infer_target_dir_root_level_in_templates_root_stays_in_root(self):
        templates_root = self.test_dir / "templates"
        templates_root.mkdir()
        (templates_root / "decision-note.md").write_text("# Decision Note\n", encoding="utf-8")

        target_dir, reason = infer_target_dir(templates_root, "decision-note.md")

        self.assertEqual(target_dir, templates_root.resolve())
        self.assertEqual(reason, "using the template file's folder")

    def test_infer_target_dir_symlinked_template_does_not_escape_root(self):
        outside = self.test_dir / "outside" / "templates"
        outside.mkdir(parents=True)
        real_template = outside / "decision-note.md"
        real_template.write_text("# Decision Note\n", encoding="utf-8")
        root = self.test_dir / "vault"
        root.mkdir()
        link = root / "link-note.md"
        try:
            link.symlink_to(real_template)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not supported on this platform")

        target_dir, _ = infer_target_dir(root, "link-note.md")

        self.assertEqual(target_dir, root.resolve())

    def test_build_template_context_symlinked_ancestor_does_not_escape_root(self):
        outside = self.test_dir / "outside"
        outside_templates = outside / "templates"
        outside_templates.mkdir(parents=True)
        (outside_templates / "decision-note.md").write_text("# Decision Note\n", encoding="utf-8")
        (outside / "decision-note.md").write_text("# Decision Note\n", encoding="utf-8")
        root = self.test_dir / "vault"
        root.mkdir()
        link = root / "linked"
        try:
            link.symlink_to(outside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not supported on this platform")

        hits = [{"rel_path": "linked/templates/decision-note.md", "score": 0.9, "start": 0, "end": 15}]
        context = build_template_context(root, "decision note", hits, limit=3)

        self.assertEqual(Path(context["target_dir"]), root.resolve())
        self.assertEqual(context["target_dir_reason"], "using the template file's folder")

        plain_hits = [{"rel_path": "linked/decision-note.md", "score": 0.9, "start": 0, "end": 15}]
        plain_context = build_template_context(root, "decision note", plain_hits, limit=3)

        self.assertEqual(Path(plain_context["target_dir"]), root.resolve())
        self.assertEqual(plain_context["target_dir_reason"], "using the template file's folder")

    def test_build_template_context_retargeted_symlink_does_not_escape_root(self):
        root = self.test_dir / "vault"
        inside = root / "inside"
        inside.mkdir(parents=True)
        (inside / "decision-note.md").write_text("# Decision Note\n", encoding="utf-8")
        (inside / "existing-note.md").write_text("# Existing Note\n", encoding="utf-8")

        outside = self.test_dir / "outside"
        outside.mkdir()
        (outside / "secret.md").write_text("# Secret\n", encoding="utf-8")

        link = root / "linked"
        try:
            link.symlink_to(inside, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("symlinks are not supported on this platform")

        def retarget_after_validation(*args, **kwargs):
            result = infer_target_dir(*args, **kwargs)
            link.unlink()
            link.symlink_to(outside, target_is_directory=True)
            return result

        hits = [{"rel_path": "linked/decision-note.md", "score": 0.9, "start": 0, "end": 15}]
        with mock.patch("sem_ctx.creation.infer_target_dir", side_effect=retarget_after_validation):
            context = build_template_context(root, "decision note", hits, limit=3)

        self.assertEqual(Path(context["target_dir"]), inside.resolve())
        self.assertEqual([item["name"] for item in context["nearby_files"]], ["existing-note.md"])

    def test_infer_target_dir_clamps_parent_traversal_to_root(self):
        target_dir, _ = infer_target_dir(self.test_dir, "../templates/decision-note.md")

        self.assertEqual(target_dir, self.test_dir.resolve())

    def test_tokens_preserve_unicode_and_normalize_nfc(self):
        self.assertEqual(_tokens("café"), {"café"})
        self.assertEqual(_tokens("cafe\u0301"), {"café"})
        self.assertEqual(_tokens("note_café"), {"note", "café"})

    def test_non_ascii_template_filename_qualifies_for_matching_query(self):
        template = self.write_markdown("notes/日本語.md", "# 日本語\n")
        hits = [{"rel_path": "notes/日本語.md", "score": 0.5, "start": 0, "end": 5}]

        context = build_template_context(self.test_dir, "日本語", hits, limit=3)

        self.assertEqual(Path(context["template_path"]), template.resolve())
        self.assertEqual(context["template_relative_path"], "notes/日本語.md")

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

    def test_cli_keyboard_interrupt_prints_to_stderr_and_exits_130(self):
        with mock.patch("sem_ctx.cli._run", side_effect=KeyboardInterrupt):
            code, out, err = self.run_cli("search", "apple", "--json")

        self.assertEqual(code, 130)
        self.assertEqual(out, "")
        self.assertIn("Operation cancelled by user.", err)

    def test_resolve_target_dir_rejects_non_string_config_values(self):
        local_json = self._isolated_cwd / ".sem-ctx.json"
        for bad_value in (5, False, 0):
            local_json.write_text(json.dumps({"SEM_CTX_DIR": bad_value}), encoding="utf-8")
            with self.assertRaises(ValueError) as ctx:
                resolve_target_dir(None)
            self.assertIn(".sem-ctx.json", str(ctx.exception))

            code, _, err = self.run_cli("search", "apple")
            self.assertEqual(code, 1)
            self.assertIn("Error:", err)
            self.assertIn(".sem-ctx.json", err)
            self.assertNotIn("Traceback", err)

        local_json.unlink()
        self._isolated_global_config.write_text(json.dumps({"default_dir": 5}), encoding="utf-8")
        with self.assertRaises(ValueError) as ctx:
            resolve_target_dir(None)
        self.assertIn("Global config 'default_dir'", str(ctx.exception))

    def test_resolve_target_dir_expands_tilde_from_local_configs(self):
        fake_home = self.test_dir / "fake_home"
        notes_dir = fake_home / "notes"
        notes_dir.mkdir(parents=True)
        os.environ["HOME"] = str(fake_home)
        os.environ["USERPROFILE"] = str(fake_home)

        local_json = self._isolated_cwd / ".sem-ctx.json"
        local_json.write_text(json.dumps({"SEM_CTX_DIR": "~/notes"}), encoding="utf-8")
        self.assertEqual(resolve_target_dir(None), notes_dir.resolve())

        local_json.unlink()
        (self._isolated_cwd / ".env").write_text("SEM_CTX_DIR=~/notes\n", encoding="utf-8")
        self.assertEqual(resolve_target_dir(None), notes_dir.resolve())

        (self._isolated_cwd / ".env").unlink()
        local_json.write_text(json.dumps({"SEM_CTX_DIR": "~unknown/notes"}), encoding="utf-8")
        with mock.patch.object(Path, "expanduser", side_effect=RuntimeError("Could not determine home directory.")):
            with self.assertRaises(ValueError) as ctx:
                resolve_target_dir(None)
        self.assertIn(".sem-ctx.json", str(ctx.exception))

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

    def test_search_and_template_warn_when_cache_save_fails(self):
        self.stub_embeddings()
        self.write_markdown("apple.md", "Apples are red and crunchy.")

        with mock.patch("sem_ctx.core.save_cache", side_effect=PermissionError("denied")):
            code, out, err = self.run_cli("--dir", str(self.test_dir), "search", "apple", "--json", "-n", "1")
            self.assertEqual(code, 0)
            results = json.loads(out)
            self.assertEqual(len(results), 1)
            self.assertEqual(Path(results[0]["path"]).name, "apple.md")
            self.assertEqual(err.count("Warning: Could not save the index cache"), 1)
            self.assertIn("denied", err)

            code, out, err = self.run_cli("--dir", str(self.test_dir), "template", "banana note", "--json")
            self.assertEqual(code, 1)
            self.assertIsNone(json.loads(out)["template_path"])
            self.assertEqual(err.count("Warning: Could not save the index cache"), 1)
            self.assertIn("denied", err)

            self.write_markdown("work-items/work-item-template.md", "# Work Item\n\n## Acceptance Criteria\n")
            self.write_markdown("work-items/fix-login.md", "# Fix login\n")

            code, out, err = self.run_cli("--dir", str(self.test_dir), "template", "work item", "--json")
            self.assertEqual(code, 0)
            context = json.loads(out)
            self.assertEqual(context["template_relative_path"], "work-items/work-item-template.md")
            self.assertEqual(err.count("Warning: Could not save the index cache"), 1)
            self.assertIn("denied", err)

            code, _, err = self.run_cli("--dir", str(self.test_dir), "reindex")
            self.assertEqual(code, 1)
            self.assertIn("Error:", err)
            self.assertIn("denied", err)
            self.assertNotIn("Warning: Could not save the index cache", err)

    def test_load_cache_returns_empty_when_exists_raises_permission_error(self):
        cache_file = get_cache_file_path(self.test_dir)
        original_exists = Path.exists

        def exists_denied_for_cache(path_self, *args, **kwargs):
            if path_self == cache_file:
                raise PermissionError("denied")
            return original_exists(path_self, *args, **kwargs)

        err = StringIO()
        with mock.patch.object(Path, "exists", exists_denied_for_cache), redirect_stderr(err):
            cache_data = load_cache(self.test_dir)

        self.assertEqual(cache_data["files"], {})
        self.assertEqual(cache_data["target_dir"], str(self.test_dir.resolve()))
        self.assertEqual(err.getvalue(), "")

        # A missing cache file stays silent too.
        err = StringIO()
        with redirect_stderr(err):
            missing_data = load_cache(self.test_dir)
        self.assertEqual(missing_data["files"], {})
        self.assertEqual(err.getvalue(), "")

    def test_load_cache_propagates_non_oserror_from_exists(self):
        cache_file = get_cache_file_path(self.test_dir)
        original_exists = Path.exists

        def exists_boom_for_cache(path_self, *args, **kwargs):
            if path_self == cache_file:
                raise RuntimeError("boom")
            return original_exists(path_self, *args, **kwargs)

        with mock.patch.object(Path, "exists", exists_boom_for_cache):
            with self.assertRaisesRegex(RuntimeError, "boom"):
                load_cache(self.test_dir)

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
    def test_cache_and_global_config_use_private_permissions(self):
        previous_umask = os.umask(0o022)
        self.addCleanup(os.umask, previous_umask)

        private_cache_dir = self.test_dir / "private-cache"
        cache_module.get_cache_dir = lambda: private_cache_dir
        save_cache(self.test_dir, load_cache(self.test_dir))
        cache_file = get_cache_file_path(self.test_dir)
        self.assertEqual(stat.S_IMODE(private_cache_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(cache_file.stat().st_mode), 0o600)

        # Saving again tightens a loosened existing cache file.
        os.chmod(cache_file, 0o644)
        save_cache(self.test_dir, load_cache(self.test_dir))
        self.assertEqual(stat.S_IMODE(cache_file.stat().st_mode), 0o600)

        # New global config is 0600 in a 0700 directory.
        private_cfg_dir = self.test_dir / "private-cfg"
        self._isolated_global_config = private_cfg_dir / "config.json"
        set_default_target_dir(str(self.test_dir))
        self.assertEqual(stat.S_IMODE(private_cfg_dir.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self._isolated_global_config.stat().st_mode), 0o600)

        # Existing global config keeps the mode the user gave it, and existing dir is not chmodded.
        os.chmod(private_cfg_dir, 0o755)
        os.chmod(self._isolated_global_config, 0o640)
        set_default_target_dir(str(self.test_dir))
        self.assertEqual(stat.S_IMODE(private_cfg_dir.stat().st_mode), 0o755)
        self.assertEqual(stat.S_IMODE(self._isolated_global_config.stat().st_mode), 0o640)

    def test_atomic_write_bytes_opens_temp_file_with_default_mode(self):
        real_open = os.open
        seen_modes = []

        def recording_open(path, flags, mode=0o777):
            seen_modes.append(mode)
            return real_open(path, flags, mode)

        target = self.test_dir / "secret.json"
        target.write_bytes(b"{}")
        with mock.patch.object(os, "open", side_effect=recording_open):
            atomic_write_bytes(target, b'{"a": 1}', default_mode=0o600)

        self.assertEqual(seen_modes, [0o600])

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

    # --- Agent instructions and skills setup (`agents install`) ---

    # Use an executable suffix on Windows so generic setup tests bypass
    # npx.cmd/extensionless shim resolution when mocking subprocess.run.
    FAKE_NPX = r"C:\Program Files\nodejs\npx.exe" if os.name == "nt" else "/usr/bin/npx"

    def _write_fake_skill(self, project_dir: Path, agent_dir: str = ".agents") -> Path:
        skill_dir = project_dir / agent_dir / "skills" / SKILL_NAME
        skill_dir.mkdir(parents=True, exist_ok=True)
        skill_md = skill_dir / "SKILL.md"
        if skill_md.exists():
            skill_md.unlink()
        skill_md.write_text(f"---\nname: {SKILL_NAME}\ndescription: fake\n---\n", encoding="utf-8")
        return skill_md

    def test_packaged_skill_loads_with_frontmatter(self):
        skill_dir = resources.files("sem_ctx").joinpath("skills", SKILL_NAME)
        with resources.as_file(skill_dir) as materialized:
            skill_md = materialized / "SKILL.md"
            self.assertTrue(skill_md.is_file())
            text = skill_md.read_text(encoding="utf-8")

        self.assertTrue(text.startswith("---\n"))
        frontmatter = text.split("---\n", 2)[1]
        self.assertIn(f"name: {SKILL_NAME}\n", frontmatter)
        self.assertIn("description:", frontmatter)
        self.assertIn("sem-ctx search", text)
        self.assertIn("sem-ctx template", text)
        self.assertIn("SEM_CTX_DIR", text)

    def test_cli_agents_help_and_agents_install_help_skip_prerequisites(self):
        with mock.patch("sem_ctx.agents.shutil.which", return_value=None):
            code, out, err = self.run_cli("agents")
            self.assertEqual(code, 0)
            self.assertIn("install", out)
            self.assertEqual(err, "")

            code, out, err = self.run_cli("agents", "install", "--help")
            self.assertEqual(code, 0)
            self.assertIn("--agent", out)
            self.assertIn("--yes", out)
            self.assertEqual(err, "")

    def test_agents_install_fresh_project_defaults_to_cwd_ignoring_sem_ctx_dir(self):
        other_notes = self.test_dir / "notes"
        other_notes.mkdir()
        os.environ["SEM_CTX_DIR"] = str(other_notes)
        project_dir = self.test_dir / "my project"
        project_dir.mkdir()
        os.chdir(project_dir)

        calls = []

        def fake_run(cmd, cwd, check, shell, env=None):
            calls.append((cmd, cwd, check, shell, env))
            self.assertTrue((Path(cmd[4]) / "SKILL.md").is_file())
            self._write_fake_skill(Path(cwd), ".claude")
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch("sem_ctx.agents.shutil.which", return_value=self.FAKE_NPX), \
                mock.patch("sem_ctx.agents.subprocess.run", side_effect=fake_run):
            code, out, err = self.run_cli("agents", "install", "--agent", "claude-code", "--yes")

        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("created", out)
        self.assertIn(SKILL_NAME, out)
        self.assertEqual(len(calls), 1)
        cmd, cwd, check, shell, _env = calls[0]
        self.assertFalse(shell)
        self.assertFalse(check)
        self.assertEqual(cwd, str(project_dir.resolve()))
        self.assertEqual(cmd[:4], [self.FAKE_NPX, "--yes", SKILLS_PACKAGE, "add"])
        self.assertTrue(Path(cmd[4]).is_absolute())
        self.assertEqual(
            cmd[5:],
            [
                "--skill",
                SKILL_NAME,
                "--project",
                "--copy",
                "--no-lockfile",
                "--no-gitignore",
                "--agent",
                "claude-code",
                "--yes",
            ],
        )
        agents_md = project_dir / "AGENTS.md"
        self.assertTrue(agents_md.is_file())
        self.assertIn(BEGIN_MARKER, agents_md.read_text(encoding="utf-8"))
        self.assertFalse((other_notes / "AGENTS.md").exists())

    def test_agents_install_supports_positional_path_and_global_dir_and_rejects_conflict(self):
        project_a = self.test_dir / "proj a"
        project_b = self.test_dir / "proj b"
        project_a.mkdir()
        project_b.mkdir()
        seen_cwds = []

        def fake_run(cmd, cwd, check, shell, **_kwargs):
            seen_cwds.append(cwd)
            self._write_fake_skill(Path(cwd))
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch("sem_ctx.agents.shutil.which", return_value=self.FAKE_NPX), \
                mock.patch("sem_ctx.agents.subprocess.run", side_effect=fake_run):
            code, _, _ = self.run_cli("agents", "install", str(project_a))
            self.assertEqual(code, 0)
            code, _, _ = self.run_cli("--dir", str(project_b), "agents", "install")
            self.assertEqual(code, 0)
            code, _, err = self.run_cli("--dir", str(project_a), "agents", "install", str(project_b))
            self.assertEqual(code, 1)
            self.assertIn("Conflicting target directories", err)

        self.assertEqual(seen_cwds, [str(project_a.resolve()), str(project_b.resolve())])

    def test_agents_install_deduplicates_agents_and_omits_yes_by_default(self):
        project_dir = self.test_dir / "proj"
        project_dir.mkdir()
        seen_cmds = []

        def fake_run(cmd, cwd, check, shell, **_kwargs):
            seen_cmds.append(cmd)
            self._write_fake_skill(Path(cwd), ".agents")
            self._write_fake_skill(Path(cwd), ".claude")
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch("sem_ctx.agents.shutil.which", return_value=self.FAKE_NPX), \
                mock.patch("sem_ctx.agents.subprocess.run", side_effect=fake_run):
            code, _, _ = self.run_cli(
                "agents",
                "install",
                str(project_dir),
                "--agent",
                "codex",
                "--agent",
                "claude-code",
                "--agent",
                "codex",
            )

        self.assertEqual(code, 0)
        cmd = seen_cmds[0]
        self.assertEqual(cmd[cmd.index("--agent"):], ["--agent", "codex", "--agent", "claude-code"])
        # The leading '--yes' belongs to npx, not the skills subcommand at the end.
        self.assertEqual(cmd.count("--yes"), 1)

    def test_agents_install_preserves_other_tool_block_crlf_and_is_idempotent(self):
        project_dir = self.test_dir / "proj"
        project_dir.mkdir()
        agents_path = project_dir / "AGENTS.md"
        other_block = (
            "<!-- OTHER-TOOL:BEGIN -->\r\n"
            "Other tool instructions.\r\n"
            "<!-- OTHER-TOOL:END -->\r\n"
        )
        old_block = (
            f"{BEGIN_MARKER}\r\n"
            "Old sem-ctx protocol.\r\n"
            f"{END_MARKER}\r\n"
        )
        agents_path.write_bytes(("# Project\r\n\r\n" + other_block + "\r\n" + old_block).encode("utf-8"))

        def fake_run(cmd, cwd, check, shell, **_kwargs):
            self._write_fake_skill(Path(cwd))
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch("sem_ctx.agents.shutil.which", return_value=self.FAKE_NPX), \
                mock.patch("sem_ctx.agents.subprocess.run", side_effect=fake_run):
            code, out1, _ = self.run_cli("agents", "install", str(project_dir))
            self.assertEqual(code, 0)
            self.assertIn("updated", out1)
            first_bytes = agents_path.read_bytes()

            code, out2, _ = self.run_cli("agents", "install", str(project_dir))
            self.assertEqual(code, 0)
            self.assertIn("updated", out2)
            second_bytes = agents_path.read_bytes()

        self.assertEqual(first_bytes, second_bytes)
        text = first_bytes.decode("utf-8")
        self.assertIn(other_block, text)
        self.assertNotIn("Old sem-ctx protocol.", text)
        self.assertEqual(text.count(BEGIN_MARKER), 1)
        self.assertEqual(text.count(END_MARKER), 1)
        self.assertEqual(first_bytes.replace(b"\r\n", b"").count(b"\n"), 0)

    def test_agents_install_rejects_invalid_input_and_markers_before_invoking_npx(self):
        project_dir = self.test_dir / "proj"
        project_dir.mkdir()
        agents_path = project_dir / "AGENTS.md"
        broken = f"# Notes\n{BEGIN_MARKER}\norphan\n"
        agents_path.write_text(broken, encoding="utf-8")

        with mock.patch("sem_ctx.agents.shutil.which", return_value=self.FAKE_NPX), \
                mock.patch("sem_ctx.agents.subprocess.run") as run_mock:
            # Orphan marker
            code, _, err = self.run_cli("agents", "install", str(project_dir))
            self.assertEqual(code, 1)
            self.assertIn("markers", err)
            self.assertEqual(agents_path.read_text(encoding="utf-8"), broken)

            # Invalid UTF-8
            bad_utf8 = b"# Notes\n\xff\xfe\n"
            agents_path.write_bytes(bad_utf8)
            code, _, err = self.run_cli("agents", "install", str(project_dir))
            self.assertEqual(code, 1)
            self.assertIn("UTF-8", err)
            self.assertEqual(agents_path.read_bytes(), bad_utf8)

            # Fix AGENTS.md, test invalid agent id & missing/non-dir target
            agents_path.write_text("# Clean\n", encoding="utf-8")
            code, _, err = self.run_cli("agents", "install", str(project_dir), "--agent", "  ")
            self.assertEqual(code, 1)
            self.assertIn("empty", err)

            code, _, err = self.run_cli("agents", "install", str(project_dir), "--agent=-bad")
            self.assertEqual(code, 1)
            self.assertIn("Invalid agent id", err)

            code, _, err = self.run_cli("agents", "install", str(self.test_dir / "missing"))
            self.assertEqual(code, 1)
            self.assertIn("does not exist", err)

            code, _, err = self.run_cli("agents", "install", str(agents_path))
            self.assertEqual(code, 1)
            self.assertIn("not a directory", err)

            run_mock.assert_not_called()

    def test_agents_install_missing_npx_reports_node_install_hint_without_writing(self):
        project_dir = self.test_dir / "proj"
        project_dir.mkdir()

        with mock.patch("sem_ctx.agents.shutil.which", return_value=None):
            code, _, err = self.run_cli("agents", "install", str(project_dir))

        self.assertEqual(code, 1)
        self.assertIn("npx", err)
        self.assertIn("nodejs.org", err)
        self.assertFalse((project_dir / "AGENTS.md").exists())

    def test_agents_install_handles_cancel_child_failure_and_retry(self):
        project_dir = self.test_dir / "proj"
        project_dir.mkdir()
        responses = [
            subprocess.CompletedProcess([], 130),
            subprocess.CompletedProcess([], 2),
            subprocess.CompletedProcess([], 0),
        ]

        def fake_run(cmd, cwd, check, shell, **_kwargs):
            proc = responses.pop(0)
            if proc.returncode == 0:
                self._write_fake_skill(Path(cwd))
            return proc

        with mock.patch("sem_ctx.agents.shutil.which", return_value=self.FAKE_NPX), \
                mock.patch("sem_ctx.agents.subprocess.run", side_effect=fake_run):
            code, _, err = self.run_cli("agents", "install", str(project_dir))
            self.assertEqual(code, 130)
            self.assertIn("cancelled", err)
            self.assertIn("AGENTS.md was not updated", err)
            self.assertFalse((project_dir / "AGENTS.md").exists())

            code, _, err = self.run_cli("agents", "install", str(project_dir))
            self.assertEqual(code, 2)
            self.assertIn("exit code 2", err)
            self.assertIn("AGENTS.md was not updated", err)
            self.assertFalse((project_dir / "AGENTS.md").exists())

            code, out, err = self.run_cli("agents", "install", str(project_dir))
            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            self.assertIn("created", out)

        content = (project_dir / "AGENTS.md").read_text(encoding="utf-8")
        self.assertEqual(content.count(BEGIN_MARKER), 1)
        self.assertEqual(content.count(END_MARKER), 1)

    def test_agents_install_keyboard_interrupt_in_runner_leaves_agents_unchanged(self):
        project_dir = self.test_dir / "proj"
        project_dir.mkdir()

        def interrupted(_cmd, _cwd):
            raise KeyboardInterrupt

        with mock.patch("sem_ctx.agents.shutil.which", return_value=self.FAKE_NPX):
            with self.assertRaises(AgentSetupError) as ctx:
                install_agents(path_arg=str(project_dir), runner=interrupted)

        self.assertEqual(ctx.exception.exit_code, 130)
        self.assertIn("cancelled", str(ctx.exception))
        self.assertIn("AGENTS.md was not updated", str(ctx.exception))
        self.assertFalse((project_dir / "AGENTS.md").exists())

    def test_agents_install_preserves_concurrent_edit_during_skill_install(self):
        project_dir = self.test_dir / "proj"
        project_dir.mkdir()
        agents_path = project_dir / "AGENTS.md"
        agents_path.write_text("# Original\n", encoding="utf-8")

        def edit_during_install(cmd, cwd, check, shell, **_kwargs):
            agents_path.write_text("# Original\n\nAdded while skills ran.\n", encoding="utf-8")
            self._write_fake_skill(Path(cwd))
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch("sem_ctx.agents.shutil.which", return_value=self.FAKE_NPX), \
                mock.patch("sem_ctx.agents.subprocess.run", side_effect=edit_during_install):
            code, _, _ = self.run_cli("agents", "install", str(project_dir))

        self.assertEqual(code, 0)
        content = agents_path.read_text(encoding="utf-8")
        self.assertIn("Added while skills ran.", content)
        self.assertEqual(content.count(BEGIN_MARKER), 1)
        self.assertEqual(content.count(END_MARKER), 1)

    def test_agents_install_reports_partial_failure_when_write_fails_after_skills(self):
        project_dir = self.test_dir / "proj"
        project_dir.mkdir()

        def fake_run(cmd, cwd, check, shell, **_kwargs):
            self._write_fake_skill(Path(cwd))
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch("sem_ctx.agents.shutil.which", return_value=self.FAKE_NPX), \
                mock.patch("sem_ctx.agents.subprocess.run", side_effect=fake_run), \
                mock.patch("sem_ctx.protocol.atomic_write_bytes", side_effect=PermissionError("read-only")):
            code, _, err = self.run_cli("agents", "install", str(project_dir))

        self.assertEqual(code, 1)
        self.assertIn(f"Installed the '{SKILL_NAME}' skill", err)
        self.assertIn("read-only", err)
        self.assertIn("Re-run 'sem-ctx agents install'", err)

    def test_commit_protocol_update_refuses_to_overwrite_broken_concurrent_edit(self):
        agents_path = self.test_dir / "AGENTS.md"
        agents_path.write_text("# Start\n", encoding="utf-8")
        prepared = prepare_protocol_update(agents_path, protocol_text="# P\n")
        broken = f"# Start\n{BEGIN_MARKER}\nbroken concurrent edit\n"
        agents_path.write_text(broken, encoding="utf-8")

        with self.assertRaises(ValueError):
            commit_protocol_update(prepared, protocol_text="# P\n")

        self.assertEqual(agents_path.read_text(encoding="utf-8"), broken)

    @unittest.skipIf(os.name == "nt", "symlinks need extra privileges on Windows")
    def test_agents_install_through_symlink_updates_target_and_keeps_link(self):
        project_dir = self.test_dir / "proj"
        project_dir.mkdir()
        target = project_dir / "CLAUDE.md"
        target.write_text("# Claude\n", encoding="utf-8")
        os.chmod(target, 0o640)
        link = project_dir / "AGENTS.md"
        link.symlink_to(target.name)

        def fake_run(cmd, cwd, check, shell, **_kwargs):
            self.assertEqual(cwd, str(project_dir.resolve()))
            self._write_fake_skill(Path(cwd))
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch("sem_ctx.agents.shutil.which", return_value=self.FAKE_NPX), \
                mock.patch("sem_ctx.agents.subprocess.run", side_effect=fake_run):
            code, _, _ = self.run_cli("agents", "install", str(project_dir))

        self.assertEqual(code, 0)
        self.assertTrue(link.is_symlink())
        self.assertIn(BEGIN_MARKER, target.read_text(encoding="utf-8"))
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o640)

    def test_agents_install_zero_exit_without_skill_copy_leaves_agents_unchanged(self):
        project_dir = self.test_dir / "proj"
        project_dir.mkdir()

        def declined_zero_exit(cmd, cwd, check, shell, **_kwargs):
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch("sem_ctx.agents.shutil.which", return_value=self.FAKE_NPX), \
                mock.patch("sem_ctx.agents.subprocess.run", side_effect=declined_zero_exit):
            code, out, err = self.run_cli("agents", "install", str(project_dir))

        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("cancelled or did not install", err)
        self.assertIn("AGENTS.md was not updated", err)
        self.assertFalse((project_dir / "AGENTS.md").exists())

    def test_agents_install_zero_exit_decline_with_existing_skill_does_not_claim_success(self):
        project_dir = self.test_dir / "proj"
        project_dir.mkdir()
        self._write_fake_skill(project_dir, ".agents")

        def declined_zero_exit(cmd, cwd, check, shell, **_kwargs):
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch("sem_ctx.agents.shutil.which", return_value=self.FAKE_NPX), \
                mock.patch("sem_ctx.agents.subprocess.run", side_effect=declined_zero_exit):
            code, out, err = self.run_cli("agents", "install", str(project_dir))

        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("cancelled or did not install", err)
        self.assertIn("AGENTS.md was not updated", err)
        self.assertFalse((project_dir / "AGENTS.md").exists())

    def test_agents_install_windows_npx_cmd_resolves_to_node_and_npx_cli_js(self):
        win_node_dir = self.test_dir / "Tools & SDKs" / "node %1"
        npx_cmd = win_node_dir / "npx.cmd"
        node_exe = win_node_dir / "node.exe"
        npx_cli_js = win_node_dir / "node_modules" / "npm" / "bin" / "npx-cli.js"
        npx_cli_js.parent.mkdir(parents=True)
        npx_cmd.write_text("@echo off\r\n", encoding="utf-8")
        node_exe.write_text("", encoding="utf-8")
        npx_cli_js.write_text("", encoding="utf-8")

        skill_source = self.test_dir / "pkg (a & b) %TEMP%!^" / "sem-ctx"
        with mock.patch("sem_ctx.agents._is_windows", return_value=True):
            prefix = resolve_npx_command(str(npx_cmd))
        self.assertEqual(prefix, [str(node_exe.resolve()), str(npx_cli_js.resolve())])

        cmd = build_skills_command(prefix, skill_source, agents=["claude-code"], yes=True)
        self.assertEqual(cmd[:2], [str(node_exe.resolve()), str(npx_cli_js.resolve())])
        self.assertEqual(cmd[5], str(skill_source))
        self.assertEqual(cmd[cmd.index("--agent") + 1], "claude-code")

    def test_agents_install_windows_npx_cmd_uses_npm_prefix_js_fallback(self):
        win_node_dir = self.test_dir / "node-bin"
        prefix_dir = self.test_dir / "npm-prefix"
        npx_cmd = win_node_dir / "npx.cmd"
        node_exe = win_node_dir / "node.exe"
        prefix_js = win_node_dir / "node_modules" / "npm" / "bin" / "npm-prefix.js"
        prefix_cli_js = prefix_dir / "node_modules" / "npm" / "bin" / "npx-cli.js"
        prefix_js.parent.mkdir(parents=True)
        prefix_cli_js.parent.mkdir(parents=True)
        npx_cmd.write_text("@echo off\r\n", encoding="utf-8")
        node_exe.write_text("", encoding="utf-8")
        prefix_js.write_text("", encoding="utf-8")
        prefix_cli_js.write_text("", encoding="utf-8")

        def fake_prefix_run(cmd, capture_output, text, check, shell):
            self.assertEqual(cmd, [str(node_exe.resolve()), str(prefix_js.resolve())])
            self.assertFalse(shell)
            return subprocess.CompletedProcess(cmd, 0, stdout=f"{prefix_dir}\n", stderr="")

        with mock.patch("sem_ctx.agents._is_windows", return_value=True), \
                mock.patch("sem_ctx.agents.subprocess.run", side_effect=fake_prefix_run):
            prefix = resolve_npx_command(str(npx_cmd))

        self.assertEqual(prefix, [str(node_exe.resolve()), str(prefix_cli_js.resolve())])

    def test_agents_install_windows_npx_cmd_refuses_shell_fallback_when_cli_missing(self):
        win_node_dir = self.test_dir / "broken-node"
        win_node_dir.mkdir()
        npx_cmd = win_node_dir / "npx.cmd"
        node_exe = win_node_dir / "node.exe"
        npx_cmd.write_text("@echo off\r\n", encoding="utf-8")
        node_exe.write_text("", encoding="utf-8")

        with mock.patch("sem_ctx.agents._is_windows", return_value=True), \
                mock.patch("sem_ctx.agents.subprocess.run") as run_mock:
            with self.assertRaises(AgentSetupError) as ctx:
                resolve_npx_command(str(npx_cmd))

        self.assertIn("npx-cli.js", str(ctx.exception))
        self.assertIn("nodejs.org", str(ctx.exception))
        run_mock.assert_not_called()

        # Also fail cleanly when node itself is missing.
        node_exe.unlink()
        with mock.patch("sem_ctx.agents._is_windows", return_value=True), \
                mock.patch("sem_ctx.agents.shutil.which", return_value=None):
            with self.assertRaises(AgentSetupError) as ctx:
                resolve_npx_command(str(npx_cmd))
        self.assertIn("node", str(ctx.exception).lower())
        self.assertIn("nodejs.org", str(ctx.exception))

    def test_run_skills_installer_sets_isolated_xdg_state_home_to_suppress_find_skills(self):
        seen_state_homes = []

        def fake_run(cmd, cwd, check, shell, env=None):
            self.assertIsNotNone(env)
            state_home = Path(env["XDG_STATE_HOME"])
            seen_state_homes.append(state_home)
            lock_path = state_home / "skills" / ".skill-lock.json"
            self.assertTrue(lock_path.is_file())
            lock_data = json.loads(lock_path.read_text(encoding="utf-8"))
            self.assertEqual(lock_data["version"], 3)
            self.assertEqual(lock_data["skills"], {})
            self.assertTrue(lock_data["dismissed"]["findSkillsPrompt"])
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch("sem_ctx.agents.subprocess.run", side_effect=fake_run):
            run_skills_installer([self.FAKE_NPX, "--version"], self.test_dir)

        self.assertEqual(len(seen_state_homes), 1)
        self.assertFalse(seen_state_homes[0].exists())

    def test_agents_install_recognizes_eve_subagent_skill_directory(self):
        project_dir = self.test_dir / "eve-proj"
        project_dir.mkdir()

        def install_eve_subagent(cmd, cwd, check, shell, **_kwargs):
            self._write_fake_skill(Path(cwd), "agent/subagents/reviewer")
            return subprocess.CompletedProcess(cmd, 0)

        def declined_zero_exit(cmd, cwd, check, shell, **_kwargs):
            return subprocess.CompletedProcess(cmd, 0)

        # Fresh install into an Eve subagent directory succeeds and writes AGENTS.md.
        with mock.patch("sem_ctx.agents.shutil.which", return_value=self.FAKE_NPX), \
                mock.patch("sem_ctx.agents.subprocess.run", side_effect=install_eve_subagent):
            code, out, err = self.run_cli("agents", "install", str(project_dir), "--agent", "eve")

        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("created", out)
        agents_path = project_dir / "AGENTS.md"
        self.assertTrue(agents_path.is_file())
        self.assertIn(BEGIN_MARKER, agents_path.read_text(encoding="utf-8"))

        # Zero-exit decline with an existing Eve subagent skill does not update AGENTS.md.
        agents_path.unlink()
        with mock.patch("sem_ctx.agents.shutil.which", return_value=self.FAKE_NPX), \
                mock.patch("sem_ctx.agents.subprocess.run", side_effect=declined_zero_exit):
            code, out, err = self.run_cli("agents", "install", str(project_dir), "--agent", "eve")

        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("cancelled or did not install", err)
        self.assertFalse(agents_path.exists())

        # Repeat install that replaces the Eve subagent skill succeeds and writes AGENTS.md.
        with mock.patch("sem_ctx.agents.shutil.which", return_value=self.FAKE_NPX), \
                mock.patch("sem_ctx.agents.subprocess.run", side_effect=install_eve_subagent):
            code, out, err = self.run_cli("agents", "install", str(project_dir), "--agent", "eve")

        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertTrue(agents_path.is_file())
        self.assertEqual(agents_path.read_text(encoding="utf-8").count(BEGIN_MARKER), 1)

    def test_windows_exe_fake_npx_bypasses_shim_resolution(self):
        fake_win_npx = r"C:\Program Files\nodejs\npx.exe"
        with mock.patch("sem_ctx.agents._is_windows", return_value=True), \
                mock.patch("sem_ctx.agents.shutil.which", return_value=None):
            self.assertEqual(resolve_npx_command(fake_win_npx), [fake_win_npx])

    def test_agents_install_rejects_partial_install_on_category_conflict_and_completes_on_retry(self):
        project_dir = self.test_dir / "conflict-proj"
        nested_skill = project_dir / ".claude" / "skills" / SKILL_NAME / "nested" / "SKILL.md"
        nested_skill.parent.mkdir(parents=True)
        nested_skill.write_text("---\nname: nested\ndescription: nested\n---\n", encoding="utf-8")
        agents_path = project_dir / "AGENTS.md"

        def install_skipping_conflict(cmd, cwd, check, shell, **_kwargs):
            cwd_path = Path(cwd)
            self._write_fake_skill(cwd_path, ".agents")
            claude_dest = cwd_path / ".claude" / "skills" / SKILL_NAME
            if not (claude_dest.is_dir() and not (claude_dest / "SKILL.md").exists()):
                self._write_fake_skill(cwd_path, ".claude")
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch("sem_ctx.agents.shutil.which", return_value=self.FAKE_NPX), \
                mock.patch("sem_ctx.agents.subprocess.run", side_effect=install_skipping_conflict):
            code, out, err = self.run_cli(
                "agents",
                "install",
                str(project_dir),
                "--agent",
                "codex",
                "--agent",
                "claude-code",
                "--yes",
            )

        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertIn("incomplete", err)
        self.assertIn("codex (.agents/skills/sem-ctx/SKILL.md)", err)
        self.assertIn("claude-code (.claude/skills/sem-ctx/SKILL.md)", err)
        self.assertIn("AGENTS.md was not updated", err)
        self.assertFalse(agents_path.exists())
        self.assertTrue(nested_skill.is_file())

        # Resolve the category conflict and retry setup.
        moved_dir = project_dir / ".claude" / "skills" / f"{SKILL_NAME}-backup"
        (project_dir / ".claude" / "skills" / SKILL_NAME).rename(moved_dir)
        with mock.patch("sem_ctx.agents.shutil.which", return_value=self.FAKE_NPX), \
                mock.patch("sem_ctx.agents.subprocess.run", side_effect=install_skipping_conflict):
            code, out, err = self.run_cli(
                "agents",
                "install",
                str(project_dir),
                "--agent",
                "codex",
                "--agent",
                "claude-code",
                "--yes",
            )

        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("created", out)
        self.assertTrue((project_dir / ".agents" / "skills" / SKILL_NAME / "SKILL.md").is_file())
        self.assertTrue((project_dir / ".claude" / "skills" / SKILL_NAME / "SKILL.md").is_file())
        self.assertTrue((moved_dir / "nested" / "SKILL.md").is_file())
        content = agents_path.read_text(encoding="utf-8")
        self.assertEqual(content.count(BEGIN_MARKER), 1)
        self.assertEqual(content.count(END_MARKER), 1)

    def test_agents_install_shared_universal_dir_and_missing_eve_destination(self):
        project_dir = self.test_dir / "shared-proj"
        project_dir.mkdir()
        agents_path = project_dir / "AGENTS.md"

        def install_universal_only(cmd, cwd, check, shell, **_kwargs):
            self._write_fake_skill(Path(cwd), ".agents")
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch("sem_ctx.agents.shutil.which", return_value=self.FAKE_NPX), \
                mock.patch("sem_ctx.agents.subprocess.run", side_effect=install_universal_only):
            # Two universal agents share .agents/skills, so one copy satisfies both.
            code, _, err = self.run_cli(
                "agents",
                "install",
                str(project_dir),
                "--agent",
                "codex",
                "--agent",
                "cursor",
                "--yes",
            )
            self.assertEqual(code, 0)
            self.assertEqual(err, "")
            self.assertTrue(agents_path.is_file())

            # Adding eve without updating agent/skills or agent/subagents/*/skills fails.
            agents_path.unlink()
            code, out, err = self.run_cli(
                "agents",
                "install",
                str(project_dir),
                "--agent",
                "codex",
                "--agent",
                "eve",
                "--yes",
            )
            self.assertEqual(code, 1)
            self.assertEqual(out, "")
            self.assertIn("codex (.agents/skills/sem-ctx/SKILL.md)", err)
            self.assertIn("eve (agent/skills/sem-ctx/SKILL.md)", err)
            self.assertFalse(agents_path.exists())

    def test_agents_install_configured_defaults_rejects_partial_install_and_completes_on_retry(self):
        project_dir = self.test_dir / "defaults-conflict-proj"
        project_dir.mkdir()
        (project_dir / "skills.config.yaml").write_text(
            "agents:\n  default: [codex, claude-code]\n",
            encoding="utf-8",
        )
        nested_skill = project_dir / ".claude" / "skills" / SKILL_NAME / "nested" / "SKILL.md"
        nested_skill.parent.mkdir(parents=True)
        nested_skill.write_text("---\nname: nested\ndescription: nested\n---\n", encoding="utf-8")
        agents_path = project_dir / "AGENTS.md"
        os.environ["XDG_CONFIG_HOME"] = str(self.test_dir / "empty-xdg-config")
        os.environ.pop("SKILLS_CONFIG", None)
        os.environ.pop("SKILLS_NO_CONFIG", None)

        seen_cmds = []

        def fake_run(cmd, cwd, check, shell, **_kwargs):
            seen_cmds.append(cmd)
            self.assertEqual(cwd, str(project_dir.resolve()))
            self.assertFalse(shell)
            if cmd[3] == "config":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps(
                        {"config": {"agents": {"default": ["codex", "claude-code"]}}}
                    ),
                    stderr="",
                )
            cwd_path = Path(cwd)
            self._write_fake_skill(cwd_path, ".agents")
            claude_dest = cwd_path / ".claude" / "skills" / SKILL_NAME
            if not (claude_dest.is_dir() and not (claude_dest / "SKILL.md").exists()):
                self._write_fake_skill(cwd_path, ".claude")
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch("sem_ctx.agents.shutil.which", return_value=self.FAKE_NPX), \
                mock.patch("sem_ctx.agents.subprocess.run", side_effect=fake_run):
            code, out, err = self.run_cli("agents", "install", str(project_dir), "--yes")

        self.assertEqual(code, 1)
        self.assertEqual(out, "")
        self.assertEqual(seen_cmds[0], [self.FAKE_NPX, "--yes", SKILLS_PACKAGE, "config", "list", "--json"])
        self.assertEqual(seen_cmds[1][3], "add")
        self.assertNotIn("--agent", seen_cmds[1])
        self.assertIn("incomplete", err)
        self.assertIn("codex (.agents/skills/sem-ctx/SKILL.md)", err)
        self.assertIn("claude-code (.claude/skills/sem-ctx/SKILL.md)", err)
        self.assertIn("AGENTS.md was not updated", err)
        self.assertFalse(agents_path.exists())

        # Resolve the category conflict and retry with configured defaults.
        moved_dir = project_dir / ".claude" / "skills" / f"{SKILL_NAME}-backup"
        (project_dir / ".claude" / "skills" / SKILL_NAME).rename(moved_dir)
        with mock.patch("sem_ctx.agents.shutil.which", return_value=self.FAKE_NPX), \
                mock.patch("sem_ctx.agents.subprocess.run", side_effect=fake_run):
            code, out, err = self.run_cli("agents", "install", str(project_dir), "--yes")

        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertIn("created", out)
        self.assertTrue((project_dir / ".agents" / "skills" / SKILL_NAME / "SKILL.md").is_file())
        self.assertTrue((project_dir / ".claude" / "skills" / SKILL_NAME / "SKILL.md").is_file())
        content = agents_path.read_text(encoding="utf-8")
        self.assertEqual(content.count(BEGIN_MARKER), 1)
        self.assertEqual(content.count(END_MARKER), 1)

    def test_agents_install_configured_defaults_respects_include_exclude_and_no_config(self):
        project_dir = self.test_dir / "defaults-filter-proj"
        project_dir.mkdir()
        (project_dir / "skills.config.yaml").write_text(
            "agents:\n  default: [codex, claude-code]\n  exclude: [claude-code]\n",
            encoding="utf-8",
        )
        agents_path = project_dir / "AGENTS.md"
        os.environ["XDG_CONFIG_HOME"] = str(self.test_dir / "empty-xdg-config")
        os.environ.pop("SKILLS_CONFIG", None)
        os.environ.pop("SKILLS_NO_CONFIG", None)

        seen_subcommands = []

        def fake_run(cmd, cwd, check, shell, **_kwargs):
            seen_subcommands.append(cmd[3])
            if cmd[3] == "config":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps(
                        {
                            "config": {
                                "agents": {
                                    "default": ["codex", "claude-code"],
                                    "exclude": ["claude-code"],
                                }
                            }
                        }
                    ),
                    stderr="",
                )
            self._write_fake_skill(Path(cwd), ".agents")
            return subprocess.CompletedProcess(cmd, 0)

        # Excluded default (claude-code) is not required.
        with mock.patch("sem_ctx.agents.shutil.which", return_value=self.FAKE_NPX), \
                mock.patch("sem_ctx.agents.subprocess.run", side_effect=fake_run):
            code, _, err = self.run_cli("agents", "install", str(project_dir), "--yes")
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(seen_subcommands, ["config", "add"])
        self.assertTrue(agents_path.is_file())

        # Explicit --agent bypasses config list --json.
        seen_subcommands.clear()
        agents_path.unlink()
        with mock.patch("sem_ctx.agents.shutil.which", return_value=self.FAKE_NPX), \
                mock.patch("sem_ctx.agents.subprocess.run", side_effect=fake_run):
            code, _, err = self.run_cli(
                "agents", "install", str(project_dir), "--agent", "codex", "--yes"
            )
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(seen_subcommands, ["add"])

        # SKILLS_NO_CONFIG=1 skips config list --json even when skills.config.yaml exists.
        seen_subcommands.clear()
        agents_path.unlink()
        os.environ["SKILLS_NO_CONFIG"] = "1"
        with mock.patch("sem_ctx.agents.shutil.which", return_value=self.FAKE_NPX), \
                mock.patch("sem_ctx.agents.subprocess.run", side_effect=fake_run):
            code, _, err = self.run_cli("agents", "install", str(project_dir), "--yes")
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(seen_subcommands, ["add"])

    def test_agents_install_configured_defaults_include_filter_and_config_errors(self):
        project_dir = self.test_dir / "defaults-err-proj"
        project_dir.mkdir()
        (project_dir / "skills.config.yaml").write_text("agents:\n  default: [codex]\n", encoding="utf-8")
        agents_path = project_dir / "AGENTS.md"
        os.environ["XDG_CONFIG_HOME"] = str(self.test_dir / "empty-xdg-config")
        os.environ.pop("SKILLS_CONFIG", None)
        os.environ.pop("SKILLS_NO_CONFIG", None)

        # agents.include narrows defaults to only claude-code.
        def include_only_claude(cmd, cwd, check, shell, **_kwargs):
            if cmd[3] == "config":
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=json.dumps(
                        {
                            "config": {
                                "agents": {
                                    "default": ["codex", "claude-code"],
                                    "include": ["claude-code"],
                                }
                            }
                        }
                    ),
                    stderr="",
                )
            self._write_fake_skill(Path(cwd), ".agents")
            return subprocess.CompletedProcess(cmd, 0)

        with mock.patch("sem_ctx.agents.shutil.which", return_value=self.FAKE_NPX), \
                mock.patch("sem_ctx.agents.subprocess.run", side_effect=include_only_claude):
            code, _, err = self.run_cli("agents", "install", str(project_dir), "--yes")
        self.assertEqual(code, 1)
        self.assertIn("claude-code (.claude/skills/sem-ctx/SKILL.md)", err)
        self.assertNotIn("codex (.agents/skills/sem-ctx/SKILL.md)", err)
        self.assertFalse(agents_path.exists())

        # Failing config read aborts before running add or updating AGENTS.md.
        seen_subcommands = []

        def config_fail(cmd, cwd, check, shell, **_kwargs):
            seen_subcommands.append(cmd[3])
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="bad YAML")

        with mock.patch("sem_ctx.agents.shutil.which", return_value=self.FAKE_NPX), \
                mock.patch("sem_ctx.agents.subprocess.run", side_effect=config_fail):
            code, _, err = self.run_cli("agents", "install", str(project_dir), "--yes")
        self.assertEqual(code, 1)
        self.assertEqual(seen_subcommands, ["config"])
        self.assertIn("bad YAML", err)
        self.assertIn("AGENTS.md was not updated", err)
        self.assertFalse(agents_path.exists())

        # Invalid JSON from config list --json aborts before running add.
        seen_subcommands.clear()

        def config_bad_json(cmd, cwd, check, shell, **_kwargs):
            seen_subcommands.append(cmd[3])
            return subprocess.CompletedProcess(cmd, 0, stdout="{not json", stderr="")

        with mock.patch("sem_ctx.agents.shutil.which", return_value=self.FAKE_NPX), \
                mock.patch("sem_ctx.agents.subprocess.run", side_effect=config_bad_json):
            code, _, err = self.run_cli("agents", "install", str(project_dir), "--yes")
        self.assertEqual(code, 1)
        self.assertEqual(seen_subcommands, ["config"])
        self.assertIn("Could not parse", err)
        self.assertIn("AGENTS.md was not updated", err)
        self.assertFalse(agents_path.exists())

    def test_agents_install_include_without_default_and_wildcard_reject_partial_and_retry(self):
        project_dir = self.test_dir / "include-wildcard-proj"
        project_dir.mkdir()
        (project_dir / "skills.config.yaml").write_text(
            "agents:\n  include: [codex, claude-code]\n",
            encoding="utf-8",
        )
        agents_path = project_dir / "AGENTS.md"
        os.environ["XDG_CONFIG_HOME"] = str(self.test_dir / "empty-xdg-config")
        os.environ.pop("SKILLS_CONFIG", None)
        os.environ.pop("SKILLS_NO_CONFIG", None)

        def make_runner(write_claude: bool):
            def fake_run(cmd, cwd, check, shell, **_kwargs):
                if cmd[3] == "config":
                    return subprocess.CompletedProcess(
                        cmd,
                        0,
                        stdout=json.dumps(
                            {"config": {"agents": {"include": ["codex", "claude-code"]}}}
                        ),
                        stderr="",
                    )
                self._write_fake_skill(Path(cwd), ".agents")
                if write_claude:
                    self._write_fake_skill(Path(cwd), ".claude")
                return subprocess.CompletedProcess(cmd, 0)

            return fake_run

        for extra_args in ((), ("--agent", "*")):
            with self.subTest(extra_args=extra_args):
                if agents_path.exists():
                    agents_path.unlink()
                for stale in (project_dir / ".agents", project_dir / ".claude"):
                    if stale.exists():
                        shutil.rmtree(stale)

                # Partial install writes Codex only; Claude Code skipped.
                with mock.patch("sem_ctx.agents.shutil.which", return_value=self.FAKE_NPX), \
                        mock.patch("sem_ctx.agents.subprocess.run", side_effect=make_runner(False)):
                    code, _, err = self.run_cli(
                        "agents", "install", str(project_dir), *extra_args, "--yes"
                    )
                self.assertEqual(code, 1)
                self.assertIn("Installed for: codex (.agents/skills/sem-ctx/SKILL.md)", err)
                self.assertIn("Missing or skipped for: claude-code (.claude/skills/sem-ctx/SKILL.md)", err)
                self.assertIn("AGENTS.md was not updated", err)
                self.assertFalse(agents_path.exists())

                # Retry after resolving the conflict writes both copies and AGENTS.md.
                with mock.patch("sem_ctx.agents.shutil.which", return_value=self.FAKE_NPX), \
                        mock.patch("sem_ctx.agents.subprocess.run", side_effect=make_runner(True)):
                    code, _, err = self.run_cli(
                        "agents", "install", str(project_dir), *extra_args, "--yes"
                    )
                self.assertEqual(code, 0)
                self.assertEqual(err, "")
                self.assertTrue(agents_path.is_file())


if __name__ == "__main__":
    unittest.main()
