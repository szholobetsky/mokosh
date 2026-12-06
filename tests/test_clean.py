import json
import sqlite3

from mokosh.clean import clean_db, clean_text, find_boilerplate

PR = """<!--Thanks for adding this feature!-->
### Brief summary of the change made
Aliases longer than **15** characters now raise `AL06` — see [the docs](https://docs.sqlfluff.com/x) and #1234.
Thanks @alanmcruickshank!

<!-- This is an auto-generated description by cubic. -->
## Summary by cubic
Improved alias length checks.
<!-- End of auto-generated description by cubic. -->

### Pull Request checklist
- [x] Please confirm you have completed any of the necessary steps below.
- `.yml` rule test cases in `test/fixtures/rules/std_rule_cases`.

```sql
SELECT a FROM very_long_table_name AS x
```
<details><summary>Log</summary>
| col | val |
|---|---|
| max_alias_length | 15 |
</details>
![img](https://x/y.png)
> quoted line
"""


def test_structure_out_words_kept():
    t = clean_text(PR)
    assert "Aliases longer than 15 characters now raise AL06 — see the docs and ." in t
    assert "max_alias_length 15" in t and "quoted line" in t and "Log" in t
    for junk in ("<!--", "cubic", "Improved alias", "https://", "@alan", "#1234", "```", "SELECT a FROM",
                 "|---|", "[x]", "**", "`", "img", "###"):
        assert junk not in t, junk


def test_code_can_be_kept():
    assert "SELECT a FROM very_long_table_name AS x" in clean_text(PR, keep_code=True)


def test_boilerplate_is_learned_from_the_corpus():
    texts = [PR.replace("15", str(i)) + f"\nown words {i}" for i in range(30)] + ["a lone task"] * 70
    bp = find_boilerplate(texts, min_share=0.2, min_count=5)
    assert "pull request checklist" in bp and "brief summary of the change made" in bp
    assert not any("own words" in b for b in bp) and "a lone task" in bp       # 70 of 100: a template too
    t = clean_text(texts[3], frozenset(bp))
    assert "Pull Request checklist" not in t and "std_rule_cases" not in t and "own words 3" in t


def test_clean_db_keeps_the_raw_text(tmp_path):
    db = tmp_path / "t.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE TASK (ID INTEGER PRIMARY KEY, NAME TEXT, TITLE TEXT, DESCRIPTION TEXT, COMMENTS TEXT)")
    con.executemany("INSERT INTO TASK (NAME, TITLE, DESCRIPTION, COMMENTS) VALUES (?,?,?,?)",
                    [(str(i), "t", PR + f"\nthe real ask {i}", "```diff\n+1\n```\nlgtm") for i in range(25)])
    con.commit()
    con.close()
    r = clean_db(str(db), dry_run=True, log=lambda *a: None)
    assert r["tasks"] == 25
    con = sqlite3.connect(db)
    assert "DESCRIPTION_CLEAN" not in {c[1] for c in con.execute("PRAGMA table_info(TASK)")}   # dry run wrote nothing
    con.close()
    clean_db(str(db), log=lambda *a: None)
    con = sqlite3.connect(db)
    raw, clean, com = con.execute("SELECT DESCRIPTION, DESCRIPTION_CLEAN, COMMENTS_CLEAN FROM TASK WHERE NAME='7'").fetchone()
    assert raw.startswith("<!--Thanks") and clean == "the real ask 7" and com == ""
    meta = json.loads(con.execute("SELECT VALUE FROM MOKOSH_META WHERE KEY='clean'").fetchone()[0])
    assert "pull request checklist" in meta["boilerplate"]["DESCRIPTION"]
    con.close()
    clean_db(str(db), log=lambda *a: None)                                   # again: no error, same result
