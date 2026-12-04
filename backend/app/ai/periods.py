"""Parse explicit ledger periods before interpreting the requested calculation."""
import calendar
import re
from dataclasses import dataclass
from datetime import date, timedelta

import pandas as pd

MONTHS = {name.lower(): i for i in range(1, 13)
          for name in (calendar.month_name[i], calendar.month_abbr[i])}
MONTHS["sept"] = 9
NAMES = "|".join(sorted(MONTHS, key=len, reverse=True))
DAY = r"(?:[12]?[0-9]|3[01])(?:st|nd|rd|th)?"
NAMED_DATE = rf"(?:{DAY} (?:{NAMES})|(?:{NAMES}) {DAY})(?:,? \d{{4}})?"

TOKEN = re.compile(
    rf"\b(?:{NAMED_DATE}\b|\d{{4}}-\d{{2}}-\d{{2}}|\d{{4}}-\d{{2}}|(?:{NAMES})\b\.?(?:[ ,]+\d{{4}}\b)?"
    r"|(?:this|last) (?:week|month|year)|(?:last|past) \d+ days?|today|yesterday|all time|all history|(?:19|20)\d{2})\b", re.I)


@dataclass(frozen=True)
class Window:
    start: date
    end: date
    label: str

    def select(self, df):
        return df[df["date"].dt.date.between(self.start, self.end)]


def window(token, today):
    token = token.lower()
    if re.fullmatch(NAMED_DATE, token, re.I):
        fields = re.findall(r"[a-z]+|\d+", token)
        month = next(MONTHS[field] for field in fields if field in MONTHS)
        numbers = [int(field) for field in fields if field.isdigit()]
        day = date(numbers[1] if len(numbers) == 2 else today.year, month, numbers[0])
        return Window(day, day, str(day))
    if token in ("all time", "all history"):
        return Window(date.min, date.max, "all recorded dates")
    if token in ("today", "yesterday"):
        day = today - timedelta(days=int(token == "yesterday"))
        return Window(day, day, str(day))
    if re.fullmatch(r"(last|past) \d+ days?", token):
        days = int(token.split()[1])
        if not 1 <= days <= 36500:
            raise ValueError("Choose a lookback between 1 and 36,500 days.")
        start = today - timedelta(days=days - 1)
        return Window(start, today, f"{start} to {today}")
    if token.startswith(("this ", "last ")):
        relative, unit = token.split()
        freq = {"week": "W-SUN", "month": "M", "year": "Y"}[unit]
        period = pd.Period(today, freq=freq) - int(relative == "last")
    elif token[0].isalpha():
        parts = re.findall(r"[a-z]+|\d+", token)
        year = int(parts[1]) if len(parts) == 2 else today.year
        period = pd.Period(year=year, month=MONTHS[parts[0]], freq="M")
    else:
        freq = {4: "Y", 7: "M", 10: "D"}[len(token)]
        period = pd.Period(date.fromisoformat(token) if freq == "D" else token, freq=freq)
    return Window(period.start_time.date(), period.end_time.date(), str(period))


def split_periods(question, today):
    matches = list(TOKEN.finditer(question))
    windows = [window(m[0], today) for m in matches]
    if len(matches) == 1:
        match = matches[0]
        qualifier = re.search(r"\b(since|before|after|until|through|from)\s*$", question[:match.start()])
        if qualifier:
            w = windows[0]
            word = qualifier[1]
            if word in ("since", "from", "after"):
                start = w.end + timedelta(days=1) if word == "after" else w.start
                windows = [Window(start, date.max, f"from {start}")]
            else:
                end = w.start - timedelta(days=1) if word == "before" else w.end
                windows = [Window(date.min, end, f"through {end}")]
            return question[:qualifier.start()] + question[match.end():], windows
    if len(matches) == 2:
        a, b = matches
        connector = question[a.end():b.start()].strip()
        prefix = question[:a.start()]
        if connector in ("to", "through", "until", "-","–") or (
                connector == "and" and re.search(r"\bbetween\s*$", prefix)):
            start, end = windows[0].start, windows[1].end
            if end < start:
                raise ValueError("The end date must come after the start date.")
            windows = [Window(start, end, f"{start} to {end}")]
        elif not (connector in ("vs", "vs.", "versus", "compared to", "compared with")
                  or re.search(r"\bcompare\b", question)):
            raise ValueError("Use ‘July vs August’ to compare, or ‘July to August’ for one combined total.")
    if len(windows) > 2:
        raise ValueError("Choose one date range or two periods to compare.")
    return TOKEN.sub(" ", question), windows
