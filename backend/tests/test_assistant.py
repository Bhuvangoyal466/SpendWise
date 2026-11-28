import unittest
from datetime import date

from app.ai.assistant import handle_question
from app.analytics.core import transactions_to_df


class ChatTests(unittest.TestCase):
    def setUp(self):
        self.df = transactions_to_df([
            {"date": d, "category": c, "amount": a, "transaction_type": t}
            for d, c, a, t in [
                ("2026-04-01", "Dining", 800, "expense"),
                ("2026-05-01", "Music Lessons", 200, "expense"),
                ("2026-05-02", "Salary", 2000, "income"),
            ]
        ])

    def ask(self, question, **kwargs):
        return handle_question(question, self.df, kwargs.pop("goals", []),
                               today=date(2026, 5, 20), **kwargs)

    def test_spending_specificity(self):
        for q in ("How much did I spend on Dining?", "How much dining spend"):
            self.assertEqual(self.ask(q)["data_used"]["total"], 800)
        self.assertEqual(self.ask("How much did I spend?")["data_used"]["total_expenses"], 1000)
        self.assertEqual(self.ask("How much did I spend on Music Lessons?")["data_used"]["total"], 200)

    def test_followup_period(self):
        topic = "How much did I spend on Dining?"
        self.assertEqual(self.ask("What about last month?", previous_question=topic)["data_used"]["total"], 800)
        self.assertEqual(self.ask("And this month?", previous_question=topic)["data_used"]["total"], 0)

    def test_suggestions(self):
        self.assertEqual(self.ask("Why did my spending increase?")["intent"], "spending_trend")
        self.assertIn("Create a savings goal", self.ask("Can I afford my goal?")["answer"])
        goals = [{"name": name, "feasibility_note": "On track."} for name in ("Laptop", "Trip")]
        self.assertIn("Which goal", self.ask("Can I afford my goal?", goals=goals)["answer"])
        self.assertIn("On track", self.ask("Laptop", goals=goals)["answer"])
        for verb, sign in (("reduce", 1), ("increase", -1)):
            answer = self.ask(f"What if I {verb} Dining by 20%?")
            self.assertGreater(sign * answer["data_used"]["delta"]["additional_monthly_savings"], 0)
        empty = handle_question("What if I reduce Shopping by 20%?", self.df.iloc[:0], [])
        self.assertIn("Add or import", empty["answer"])
