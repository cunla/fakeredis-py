from __future__ import annotations

import bisect
import operator
from typing import TYPE_CHECKING, Callable

from fakeredis import _msgs as msgs
from fakeredis._helpers import SimpleError

from ._base_type import BaseModel

if TYPE_CHECKING:
    from fakeredis._core import Database


class TimeSeries(BaseModel):
    _model_type = b"TSDB-TYPE"

    def __init__(
        self,
        name: bytes,
        database: Database,
        retention: int = 0,
        encoding: bytes = b"compressed",
        chunk_size: int = 4096,
        duplicate_policy: bytes = b"block",
        ignore_max_time_diff: int = 0,
        ignore_max_val_diff: int = 0,
        labels: dict[bytes, bytes] | None = None,
        source_key: bytes | None = None,
    ):
        super().__init__()
        self.name = name
        self._db = database
        self.retention = retention
        self.encoding = encoding
        self.chunk_size = chunk_size
        self.duplicate_policy = duplicate_policy
        # The samples, in order of their timestamps: values[i] was taken at timestamps[i].
        self.timestamps: list[int] = []
        self.values: list[float] = []
        self.labels: dict[bytes, bytes] = labels or {}
        self.source_key = source_key
        self.ignore_max_time_diff = ignore_max_time_diff
        self.ignore_max_val_diff = ignore_max_val_diff
        self.rules: list[TimeSeriesRule] = []

    @property
    def first_timestamp(self) -> int:
        return self.timestamps[0] if self.timestamps else 0

    @property
    def max_timestamp(self) -> int:
        return self.timestamps[-1] if self.timestamps else 0

    def _find(self, timestamp: int) -> tuple[int, bool]:
        """Where the sample of `timestamp` is or would go, and whether there is one."""
        if timestamp > self.max_timestamp:  # Samples mostly arrive in order
            return len(self.timestamps), False
        ind = bisect.bisect_left(self.timestamps, timestamp)
        return ind, ind < len(self.timestamps) and self.timestamps[ind] == timestamp

    def __contains__(self, timestamp: int) -> bool:
        return self._find(timestamp)[1]

    def samples(self, from_ts: int, to_ts: int | None = None) -> list[tuple[int, float]]:
        """The (timestamp, value) pairs from `from_ts` up to and including `to_ts`, oldest first."""
        start = bisect.bisect_left(self.timestamps, from_ts)
        stop = len(self.timestamps) if to_ts is None else bisect.bisect_right(self.timestamps, to_ts)
        return list(zip(self.timestamps[start:stop], self.values[start:stop]))

    def add(self, timestamp: int, value: float, duplicate_policy: bytes | None = None) -> int | None:
        if self.retention != 0 and self.max_timestamp - timestamp > self.retention:
            raise SimpleError(msgs.TIMESERIES_TIMESTAMP_OLDER_THAN_RETENTION)
        ind, exists = self._find(timestamp)
        if exists:
            policy = (duplicate_policy or self.duplicate_policy or b"").lower()
            if policy == b"block":
                raise SimpleError(msgs.TIMESERIES_DUPLICATE_POLICY_BLOCK)
            resolve = _DUPLICATE_POLICIES.get(policy)
            self.values[ind] = value if resolve is None else resolve(self.values[ind], value)
            return timestamp
        self.timestamps.insert(ind, timestamp)
        self.values.insert(ind, value)
        self.rules = [rule for rule in self.rules if rule.dest_key.name in self._db]
        for rule in self.rules:
            rule.add_record((timestamp, value))
        return timestamp

    def incrby(self, timestamp: int, value: float) -> int | None:
        if not self.timestamps:
            return self.add(timestamp, value)
        if timestamp < self.max_timestamp:
            raise ValueError()
        if timestamp == self.max_timestamp:
            self.values[-1] += value
            return timestamp
        return self.add(timestamp, self.values[-1] + value)

    def _open_bucket(self) -> tuple[int, float] | None:
        """For the destination of a compaction rule, the bucket that LATEST reports: the one still being filled."""
        source = self._db.get(self.source_key) if self.source_key is not None else None
        rule = source.value.get_rule(self.name) if source is not None and isinstance(source.value, TimeSeries) else None
        if rule is None or len(rule.current_bucket) == 0:
            return None
        start_ts = rule.current_bucket_start_ts
        return start_ts, apply_aggregator(rule.current_bucket, start_ts, rule.bucket_duration, rule.aggregator)

    def _select(
        self,
        from_ts: int,
        to_ts: int,
        latest: bool,
        value_min: float | None,
        value_max: float | None,
        filter_ts: list[int] | None,
    ) -> list[tuple[int, float]]:
        """The samples that a range command works on, oldest first."""
        samples = self.samples(from_ts, to_ts)
        open_bucket = self._open_bucket() if latest else None
        if open_bucket is not None and from_ts <= open_bucket[0] <= to_ts:
            samples.append(open_bucket)
        if value_min is not None and value_max is not None:
            samples = [x for x in samples if value_min <= x[1] <= value_max]
        if filter_ts is not None:
            wanted = set(filter_ts)
            samples = [x for x in samples if x[0] in wanted]
        return samples

    def get(self, latest: bool = False) -> list[int | float] | None:
        open_bucket = self._open_bucket() if latest else None
        if open_bucket is not None:
            return list(open_bucket)
        if not self.timestamps:
            return None
        return [self.timestamps[-1], self.values[-1]]

    def delete(self, from_ts: int, to_ts: int) -> int:
        deleted = slice(bisect.bisect_left(self.timestamps, from_ts), bisect.bisect_right(self.timestamps, to_ts))
        prev_size = len(self.timestamps)
        del self.timestamps[deleted]
        del self.values[deleted]
        return prev_size - len(self.timestamps)

    def get_rule(self, dest_key: bytes) -> TimeSeriesRule | None:
        for rule in self.rules:
            if rule.dest_key.name == dest_key:
                return rule
        return None

    def add_rule(self, rule: TimeSeriesRule) -> None:
        self.rules.append(rule)

    def delete_rule(self, rule: TimeSeriesRule) -> None:
        self.rules.remove(rule)
        rule.dest_key.source_key = None

    def range(
        self,
        from_ts: int,
        to_ts: int,
        latest: bool,
        value_min: float | None,
        value_max: float | None,
        count: int | None,
        filter_ts: list[int] | None,
        reverse: bool,
    ) -> list[tuple[int, float]]:
        res = self._select(from_ts, to_ts, latest, value_min, value_max, filter_ts)
        if reverse:
            res.reverse()
        return res if count is None else res[:count]

    def aggregate(
        self,
        from_ts: int,
        to_ts: int,
        latest: bool,
        value_min: float | None,
        value_max: float | None,
        count: int | None,
        filter_ts: list[int] | None,
        align: int | None,
        aggregator: bytes,
        bucket_duration: int,
        bucket_timestamp: bytes | None,
        empty: bool | None,
        reverse: bool,
    ) -> list[tuple[int, float]]:
        align = align or 0
        rule = TimeSeriesRule(self, TimeSeries(b"", self._db), aggregator, bucket_duration, align)
        samples = self._select(from_ts, to_ts, latest, value_min, value_max, filter_ts)
        for x in samples:
            rule.add_record(x, bucket_timestamp)

        if len(rule.current_bucket) > 0:
            rule.apply_curr_bucket(bucket_timestamp)
        buckets = rule.dest_key
        if empty and buckets.timestamps:
            for ts in range(buckets.first_timestamp, rule.current_bucket_start_ts, bucket_duration):
                if ts not in buckets:
                    buckets.add(ts, _empty_bucket_value(rule.aggregator, samples, ts))
        res = buckets.samples(buckets.first_timestamp)
        if reverse:
            res.reverse()
        return res[:count] if count else res


# How to settle on a value for a timestamp that already has one. LAST, and no policy at all, take the new value.
_DUPLICATE_POLICIES: dict[bytes, Callable[[float, float], float]] = {
    b"first": lambda old, new: old,
    b"min": min,
    b"max": max,
    b"sum": operator.add,
}


class Aggregators:
    @staticmethod
    def var_p(values: list[float]) -> float:
        if len(values) == 0:
            return 0
        avg = sum(values) / len(values)
        return sum((x - avg) ** 2 for x in values) / len(values)

    @staticmethod
    def var_s(values: list[float]) -> float:
        if len(values) == 0:
            return 0
        avg = sum(values) / len(values)
        return sum((x - avg) ** 2 for x in values) / (len(values) - 1)

    @staticmethod
    def std_p(values: list[float]) -> float:
        return float(Aggregators.var_p(values) ** 0.5)

    @staticmethod
    def std_s(values: list[float]) -> float:
        return float(Aggregators.var_s(values) ** 0.5)


AGGREGATORS: dict[bytes, Callable[[list[float]], float]] = {
    b"avg": lambda x: sum(x) / len(x),
    b"sum": sum,
    b"min": min,
    b"max": max,
    b"range": lambda x: max(x) - min(x),
    b"count": len,
    b"first": lambda x: x[0],
    b"last": lambda x: x[-1],
    b"std.p": Aggregators.std_p,
    b"std.s": Aggregators.std_s,
    b"var.p": Aggregators.var_p,
    b"var.s": Aggregators.var_s,
    b"twa": lambda x: 0,
}


def _empty_bucket_value(aggregator: bytes, samples: list[tuple[int, float]], bucket_start_ts: int) -> float:
    """The value EMPTY reports for a bucket without samples; `samples` must be sorted by timestamp.

    `twa` should interpolate between the samples around the bucket, which is not modelled, so it reports NaN.
    """
    if aggregator in (b"sum", b"count"):
        return 0.0
    if aggregator == b"last":
        before = bisect.bisect_left(samples, (bucket_start_ts, float("-inf")))
        return samples[before - 1][1] if before > 0 else float("nan")
    return float("nan")


def apply_aggregator(
    bucket: list[tuple[int, float]], bucket_start_ts: int, bucket_duration: int, aggregator: bytes
) -> float:
    if len(bucket) == 0:
        return 0.0
    if aggregator == b"twa":
        total = 0.0
        curr_ts = bucket_start_ts
        for i, (ts, val) in enumerate(bucket):
            # next_ts = bucket[i + 1][0] if len(bucket) > i + 1 else bucket_start_ts + bucket_duration
            total += (ts - curr_ts) * val
            curr_ts = ts
        total += val * (bucket_start_ts + bucket_duration - curr_ts)

        return total / bucket_duration

    relevant_values: list[float] = [x[1] for x in bucket]
    return float(AGGREGATORS[aggregator](relevant_values))


class TimeSeriesRule:
    def __init__(
        self,
        source_key: TimeSeries,
        dest_key: TimeSeries,
        aggregator: bytes,
        bucket_duration: int,
        align_timestamp: int = 0,
    ):
        self.source_key = source_key
        self.dest_key = dest_key
        self.aggregator = aggregator.lower()
        self.bucket_duration = bucket_duration
        self.align_timestamp = align_timestamp
        self.current_bucket_start_ts: int = 0
        self.current_bucket: list[tuple[int, float]] = []
        self.dest_key.source_key = source_key.name

    def add_record(self, record: tuple[int, float], bucket_timestamp: bytes | None = None) -> bool:
        ts, _val = record
        bucket_start_ts = ts - ((ts - self.align_timestamp) % self.bucket_duration)
        if self.current_bucket_start_ts == bucket_start_ts:
            self.current_bucket.append(record)
        if (
            self.current_bucket_start_ts != bucket_start_ts
            or ts == self.current_bucket_start_ts + self.bucket_duration - 1
        ):
            should_add = self.current_bucket_start_ts != bucket_start_ts
            self.apply_curr_bucket(bucket_timestamp)
            self.current_bucket_start_ts = (
                bucket_start_ts
                if self.current_bucket_start_ts != bucket_start_ts
                else self.current_bucket_start_ts + self.bucket_duration
            )
            if should_add:
                self.current_bucket.append(record)
            return True
        return False

    def apply_curr_bucket(self, bucket_timestamp: bytes | None = None) -> None:
        if len(self.current_bucket) == 0:
            return
        value = apply_aggregator(
            self.current_bucket, self.current_bucket_start_ts, self.bucket_duration, self.aggregator
        )
        self.current_bucket = []
        timestamp = self.current_bucket_start_ts
        if bucket_timestamp == b"+":
            timestamp = int(self.current_bucket_start_ts + self.bucket_duration)
        elif bucket_timestamp == b"~":
            timestamp = int(self.current_bucket_start_ts + self.bucket_duration / 2)
        self.dest_key.add(timestamp, value)
