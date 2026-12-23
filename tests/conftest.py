"""Shared fixtures.

Everything runs with no setup. Tests that need a server are skipped unless its URL is given:

    TUPLEPROOF_TEST_POSTGRES=postgresql://user@host/scratch
    TUPLEPROOF_TEST_MYSQL=mysql://user@host

Set TUPLEPROOF_TEST_SCALE=10 to give the randomised tests ten times as many cases.
"""

from __future__ import annotations

import os

import pytest

from tupleproof.schema import Schema

SCALE = float(os.environ.get("TUPLEPROOF_TEST_SCALE", "1"))

SHOP = """
CREATE TABLE customers (
  id INT PRIMARY KEY,
  name TEXT,
  region TEXT NOT NULL
);
CREATE TABLE orders (
  id INT PRIMARY KEY,
  customer_id INT REFERENCES customers (id),
  amount INT,
  status TEXT,
  day DATE
);
"""


def scaled(n: int) -> int:
    return max(1, int(n * SCALE))


@pytest.fixture(scope="session")
def shop() -> Schema:
    return Schema.from_ddl(SHOP)


@pytest.fixture(scope="session")
def postgres_url() -> str:
    url = os.environ.get("TUPLEPROOF_TEST_POSTGRES")
    if not url:
        pytest.skip("TUPLEPROOF_TEST_POSTGRES is not set")
    return url


@pytest.fixture(scope="session")
def mysql_url() -> str:
    url = os.environ.get("TUPLEPROOF_TEST_MYSQL")
    if not url:
        pytest.skip("TUPLEPROOF_TEST_MYSQL is not set")
    return url
