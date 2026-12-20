"""The production root path agrees with independent storage and iterable builds."""

import random

import pytest
from contracting.storage.driver import Driver
from state_root_reference import driver_root
from xian_vm_core import StateRootTree

from xian.state_root import HASHED_NODE_KEYS, HASHED_NODE_PREFIXES, StateRootCache


@pytest.fixture
def driver(tmp_path):
    instance = Driver(storage_home=tmp_path)
    try:
        yield instance
    finally:
        instance.close()


def test_commits_replacements_and_rollbacks_match_both_reference_roots(driver):
    cache = StateRootCache.from_driver(driver)
    reference = StateRootCache.from_driver(driver)
    rng = random.Random(211)
    keys = [*HASHED_NODE_KEYS, *(prefix + "alice" for prefix in HASHED_NODE_PREFIXES)]
    keys += ["__unhashed", "currency.balances:bob", "x.€", "A" * 511]
    for i in range(32):
        before = cache.root_hash
        overlay = driver.committed_storage()[1]
        for _ in range(rng.randrange(24)):
            overlay.write(rng.choice(keys), rng.choice([None, b"null", b"0", b"1", b'"text"']))
        expected = driver_root(driver)
        assert cache.prepare_driver(driver) == reference.prepare(driver.pending_stored_items())
        assert (cache.root_hash, cache.leaf_count) == expected
        if i % 3:
            driver.commit()
            cache.commit()
            reference.commit()
            assert driver_root(driver) == expected
        else:
            driver.rollback()
            cache.rollback()
            reference.rollback()
            assert cache.root_hash == before

    # Switching between the two prepare interfaces rolls back the previous stage.
    committed = cache.root_hash
    driver.set("x.a", 99)
    staged = cache.prepare_driver(driver)
    assert staged != committed
    assert cache.prepare([]) == committed
    cache.prepare([("x.b", b"2")])
    assert cache.prepare_driver(driver) == staged
    cache.rollback()
    assert cache.root_hash == committed


@pytest.mark.skipif(not hasattr(StateRootTree, "prepare_overlay"), reason="older VM")
def test_native_staging_does_not_materialize_driver_items(driver, monkeypatch):
    cache = StateRootCache.from_driver(driver)
    driver.set("x.a", 42)
    expected = driver_root(driver)[0]
    monkeypatch.setattr(
        driver, "pending_stored_items", lambda: pytest.fail("copied pending writes")
    )
    assert cache.prepare_driver(driver) == expected


def test_replacing_prepared_root_with_invalid_local_key_discards_stage(driver):
    cache = StateRootCache.from_driver(driver)
    original = cache.root_hash
    block = driver.committed_storage()[1]
    block.write("a", b"1")
    assert cache.prepare_driver(driver) != original
    block.write("__" + "é" * 255, b"0")
    with pytest.raises(ValueError, match=r"512 bytes.*Max is 511"):
        cache.prepare_driver(driver)
    assert cache.root_hash == original


def test_stored_items_still_work_with_an_older_vm(driver, monkeypatch):
    monkeypatch.setattr("xian.state_root._NATIVE_STAGING", False)
    cache = StateRootCache.from_driver(driver)
    original = cache.root_hash
    driver.set("x.a", 99)
    expected = driver_root(driver)[0]
    assert cache.prepare_driver(driver) == expected
    cache.rollback()
    assert cache.root_hash == original
    cache.prepare_driver(driver)
    driver.commit()
    cache.commit()
    cache.rollback()
    assert cache.root_hash == expected
