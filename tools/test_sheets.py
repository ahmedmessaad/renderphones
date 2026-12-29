"""Checks how filled-in sheets are read. No database needed: python tools/test_sheets.py"""
import csv
import pathlib
import tempfile

import specmob as t


def write(name: str, rows: list[list[str]], encoding: str = "utf-8-sig", delimiter: str = ";") -> None:
    with open(t.SHEETS / f"{name}.csv", "w", newline="", encoding=encoding) as f:
        csv.writer(f, delimiter=delimiter).writerows(rows)


def main() -> None:
    for text, want in {"1099": 1099, "1,099.00": 1099, "1.099,00": 1099, "749,5": 749.5, "$799": 799, "1 099,00 €": 1099, "1,099": 1099}.items():
        assert float(t.amount(text)) == want, text
    for bad in ("", "abc", "5", "99999"):
        try:
            t.amount(bad)
        except ValueError:
            continue
        raise AssertionError(bad)
    with tempfile.TemporaryDirectory() as d:
        t.SHEETS = pathlib.Path(d)
        links = ["listing_id", "market", "phone"] + t.FILL["links"]
        page = "https://www.apple.com/shop/buy-iphone"
        write("links", [links, ["1", "us", "A", "yes", "1,099.00", page], ["2", "uk", "B", "No", "", ""], ["3", "de", "C", "", "", ""]])
        # Excel on Windows can save as cp1252, with commas.
        write("verdicts", [["phone_id", "market", "phone", "verdict", "skip_if", "give_up", "status"] + t.FILL["verdicts"],
                           ["7", "us", "A", "It’s good, really", "you want zoom", "zoom", "", "yes"]], "cp1252", ",")
        todo, bad = t.plan("Ahmed")
        assert not bad, bad
        assert [q for q, _ in todo] == [t.CHECK_LINK, t.SOURCE, t.PRICE, t.CHECK_LINK, t.VERDICT]
        assert todo[0][1] == (1, "listed", "Ahmed") and todo[3][1] == (2, "not_listed", "Ahmed")
        assert todo[4][1][2] == "It’s good, really"
        for sql, args in todo:
            assert sql.count("%s") == len(args)
        write("links", [links, ["1", "us", "A", "yes", "1099", "https://www.amazon.com/dp/B0"], ["2", "uk", "B", "maybe", "", ""]])
        assert len(t.plan("Ahmed")[1]) == 2
    print("ok")


if __name__ == "__main__":
    main()
