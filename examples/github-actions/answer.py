"""Example app for `tracemind ci --cmd "python answer.py"`.

Reads one question from stdin and prints the answer. Replace the body with a call
into your real app (your RAG pipeline, agent, or prompt + model call).
"""
import sys

question = sys.stdin.read().strip()
print(f"(replace me) You asked: {question}")
