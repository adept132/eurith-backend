"""Парсер CSV тренировок: Strong (современный и легаси) + наш «Eurith CSV v1».

Модуль намеренно чистый (без БД и FastAPI) — это самая хрупкая часть импорта,
и она должна целиком покрываться тестами. Резолв упражнений и запись в базу
живут в роутере.

Ключевые решения:
- колонки читаем ТОЛЬКО по именам из шапки, не по позициям — это разом
  покрывает и современный Strong (',' без единиц), и легаси (';' + Weight Unit);
- единица веса берётся из колонки Weight Unit, если она есть, иначе — из
  переданной default_unit (её у пользователя спрашивает UI).
"""

from api.schemas.actual_numbers import actual_reps, actual_weight
from copy import deepcopy
from api.schemas.exercise_tracking import TrackingSetSnapshot, TrackingValidationError
from api.schemas.workout_import import ParsedTrackingFact, AmbiguousTrackingImport
import csv
import math
import hashlib
import io
import json
from pydantic import ValidationError
from api.schemas.analytics_context import WorkoutAnalyticsSnapshot, SetLoadSnapshot, AnomalyReview
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional

from api.services.csv_format import (
    COL_COMPLETED,
    COL_DATE,
    COL_DISTANCE,
    COL_DURATION,
    COL_EFFORT,
    COL_EXERCISE_ID,
    COL_EXERCISE_NAME,
    COL_NOTES,
    COL_PARENT_SET_ORDER,
    COL_REPS,
    COL_RPE,
    COL_SECONDS,
    COL_SET_ORDER,
    COL_SET_TYPE,
    COL_SUPERSET_GROUP,
    COL_SUPERSET_ROUND,
    COL_WEIGHT,
    COL_WEIGHT_UNIT,
    COL_WORKOUT_NAME,
    COL_WORKOUT_NOTES,
    DATE_FORMAT,
    DEFAULT_WORKOUT_NAME,
    UNIT_KG,
    normalize_unit,
    parse_duration,
    rpe_to_effort,
    unit_to_kg,
)

VALID_SET_TYPES = {"normal", "warmup", "drop"}


@dataclass
class ParsedSet:
    set_order: int
    weight_kg: Optional[float] = None
    reps: Optional[int] = None
    notes: Optional[str] = None
    effort_level: Optional[str] = None
    set_type: str = "normal"
    is_completed: bool = True
    parent_set_order: Optional[int] = None
    superset_round: Optional[int] = None
    analytics_load_snapshot: Optional[dict] = None
    anomaly_review: Optional[dict] = None
    performance_snapshot: Optional[dict] = None
    performance_revision: int = 0
    client_uuid: Optional[str] = None


@dataclass
class ParsedExercise:
    name: str
    exercise_id: Optional[int] = None
    superset_group: Optional[str] = None
    sets: List[ParsedSet] = field(default_factory=list)
    analytics_load_defaults: Optional[dict] = None
    tracking_defaults: Optional[dict] = None


@dataclass
class ParsedWorkout:
    started_at: datetime
    name: str
    import_key: str
    duration_seconds: Optional[int] = None
    notes: Optional[str] = None
    exercises: List[ParsedExercise] = field(default_factory=list)
    analytics_snapshot: Optional[dict] = None

    @property
    def total_sets(self) -> int:
        return sum(len(e.sets) for e in self.exercises)


@dataclass
class SkippedRow:
    line: int
    reason: str


@dataclass
class ParseResult:
    workouts: List[ParsedWorkout] = field(default_factory=list)
    skipped: List[SkippedRow] = field(default_factory=list)
    file_unit: Optional[str] = None  # из колонки Weight Unit, если она есть
    missing_columns: List[str] = field(default_factory=list)

    @property
    def exercise_names(self) -> List[str]:
        seen: Dict[str, None] = {}
        for w in self.workouts:
            for e in w.exercises:
                seen.setdefault(e.name, None)
        return list(seen.keys())


class CsvParseError(Exception):
    """Файл невозможно разобрать (не CSV / нет обязательных колонок)."""


def parse_tracking_import(raw, format_version):
    """Validate versioned facts without filling history from catalog or names."""
    version = str(format_version or '').strip()
    value = raw.get('performance_snapshot_json') or raw.get('performance_snapshot')
    if version not in ('', '1', '2'):
        raise CsvParseError('unsupported_tracking_format')
    if value:
        if version != '2':
            raise CsvParseError('unsupported_tracking_format: version 2 required')
        try:
            snapshot = json.loads(value) if isinstance(value, str) else value
            TrackingSetSnapshot.model_validate(snapshot)
        except (ValueError, TypeError, TrackingValidationError) as exc:
            raise CsvParseError('invalid_performance_snapshot') from exc
        # Retain exact optional-field presence; validation is not normalization.
        return ParsedTrackingFact(deepcopy(raw), deepcopy(snapshot))
    reasons = ['legacy_tracking_unknown']
    if (_to_float(raw.get(COL_WEIGHT)) or 0) < 0:
        reasons.append('negative_legacy_weight')
    return AmbiguousTrackingImport(deepcopy(raw), None, tuple(reasons))


def sniff_delimiter(text: str) -> str:
    """Определяет разделитель по шапке. Strong бывает и с ',', и с ';'."""
    header = text.lstrip("﻿").splitlines()[0] if text.strip() else ""
    try:
        return csv.Sniffer().sniff(header, delimiters=",;\t").delimiter
    except csv.Error:
        # Запасной путь: считаем разделителем тот, которого в шапке больше.
        return max(",;\t", key=header.count) if header else ","


def _clean(value: Optional[str]) -> str:
    return (value or "").strip()


def _to_float(value: Optional[str]) -> Optional[float]:
    """'82,5' и '82.5' -> 82.5 (в CSV из Excel часто десятичная запятая)."""
    raw = _clean(value).replace(",", ".")
    if not raw:
        return None
    try:
        return float(raw)
    except ValueError:
        return None


def _to_int(value: Optional[str], *, actual: bool = False) -> Optional[int]:
    if not _clean(value):
        return None
    try:
        return actual_reps(_clean(value).replace(",", "."))
    except ValueError as error:
        if actual:
            raise CsvParseError(str(error)) from error
        return None


def _to_bool(value: Optional[str], default: bool = True) -> bool:
    raw = _clean(value).lower()
    if not raw:
        return default
    return raw in ("true", "1", "yes", "y")


def _workout_key(date_iso: str, name: str) -> str:
    digest = hashlib.sha1(f"{date_iso}|{name}".encode("utf-8")).hexdigest()
    return f"strong:{digest}"


def _snapshot(raw, schema, column):
    if not _clean(raw):
        return None
    try:
        value = json.loads(raw)
        return None if value is None else schema.model_validate(value).model_dump(mode='json')
    except (ValueError, TypeError, ValidationError) as exc:
        raise CsvParseError(f'Invalid {column}') from exc


def parse_csv(text: str, default_unit: str = UNIT_KG) -> ParseResult:
    """Разбирает CSV в список тренировок.

    default_unit используется, только если в файле нет колонки Weight Unit.
    """
    if not text or not text.strip():
        raise CsvParseError("Файл пустой")

    text = text.lstrip("﻿")
    delimiter = sniff_delimiter(text)
    reader = csv.DictReader(io.StringIO(text), delimiter=delimiter)

    if not reader.fieldnames:
        raise CsvParseError("Не удалось прочитать заголовок файла")

    # Нормализуем имена колонок: регистр и пробелы у экспортов гуляют.
    field_map = {(_clean(f) or "").lower(): f for f in reader.fieldnames}

    def col(row: Dict[str, str], name: str) -> Optional[str]:
        actual = field_map.get(name.lower())
        return row.get(actual) if actual else None

    result = ParseResult()

    required = [COL_DATE, COL_EXERCISE_NAME]
    result.missing_columns = [c for c in required if c.lower() not in field_map]
    if result.missing_columns:
        raise CsvParseError(
            "В файле нет обязательных колонок: " + ", ".join(result.missing_columns)
        )

    has_unit_column = COL_WEIGHT_UNIT.lower() in field_map

    # Тренировка = (Date, Workout Name). Порядок вставки сохраняем.
    workouts: Dict[tuple, ParsedWorkout] = {}
    # (ключ тренировки, имя упражнения) -> упражнение
    exercises: Dict[tuple, ParsedExercise] = {}
    workout_metadata = {}
    exercise_metadata = {}

    for line_number, row in enumerate(reader, start=2):  # 1 — это шапка
        tracking = parse_tracking_import({name: col(row, name) for name in (COL_WEIGHT, COL_REPS, COL_SECONDS, 'performance_snapshot_json')}, col(row, 'format_version'))
        performance = tracking.performance_snapshot
        date_raw = _clean(col(row, COL_DATE))
        name_raw = _clean(col(row, COL_EXERCISE_NAME))

        if not date_raw:
            result.skipped.append(SkippedRow(line_number, "пустая дата"))
            continue
        if not name_raw:
            result.skipped.append(SkippedRow(line_number, "пустое название упражнения"))
            continue

        started_at = _parse_date(date_raw)
        if started_at is None:
            result.skipped.append(
                SkippedRow(line_number, f"не распознана дата: {date_raw!r}")
            )
            continue

        # Строки вида «Rest Timer» — служебные, у них нет номера подхода.
        set_order = _to_int(col(row, COL_SET_ORDER))
        if set_order is None:
            result.skipped.append(
                SkippedRow(
                    line_number,
                    f"нечисловой номер подхода: {_clean(col(row, COL_SET_ORDER))!r}",
                )
            )
            continue

        weight_raw = _to_float(col(row, COL_WEIGHT))
        if _clean(col(row, COL_WEIGHT)):
            if weight_raw is None or not math.isfinite(weight_raw) or weight_raw < 0:
                raise CsvParseError('actual_weight_format: finite nonnegative source number required')
        reps = _to_int(col(row, COL_REPS), actual=True)

        # Кардио: есть дистанция/время, но нет веса и повторов — наша модель
        # такое не хранит, честно сообщаем в отчёте вместо тихой потери.
        if not weight_raw and not reps and performance is None:
            distance = _to_float(col(row, COL_DISTANCE)) or 0
            seconds = _to_float(col(row, COL_SECONDS)) or 0
            reason = (
                "кардио-подход (только дистанция/время)"
                if distance or seconds
                else "пустой подход (нет веса и повторов)"
            )
            result.skipped.append(SkippedRow(line_number, reason))
            continue

        row_unit = normalize_unit(col(row, COL_WEIGHT_UNIT)) if has_unit_column else None
        unit = row_unit or default_unit
        if row_unit and result.file_unit is None:
            result.file_unit = row_unit
        # Storage is kilograms, regardless of the source file's unit.
        try:
            weight_kg = float(actual_weight(unit_to_kg(weight_raw, unit))) if weight_raw is not None else None
        except ValueError as error:
            raise CsvParseError(str(error)) from error

        workout_name = _clean(col(row, COL_WORKOUT_NAME)) or DEFAULT_WORKOUT_NAME
        source_key = _clean(col(row, 'workout_source_key'))
        instance_key = _clean(col(row, 'exercise_instance_source_key'))
        wkey = ('source', source_key) if source_key else ('legacy', date_raw, workout_name)
        session_context = _snapshot(col(row, 'analytics_snapshot_json'), WorkoutAnalyticsSnapshot, 'analytics_snapshot_json')
        defaults = _snapshot(col(row, 'analytics_load_defaults_json'), SetLoadSnapshot, 'analytics_load_defaults_json')
        load = _snapshot(col(row, 'analytics_load_snapshot_json'), SetLoadSnapshot, 'analytics_load_snapshot_json')
        review = _snapshot(col(row, 'anomaly_review_json'), AnomalyReview, 'anomaly_review_json')
        tracking_defaults = None
        if _clean(col(row, 'tracking_defaults_json')):
            if _clean(col(row, 'format_version')) != '2':
                raise CsvParseError('unsupported_tracking_format: version 2 required')
            try:
                tracking_defaults = json.loads(col(row, 'tracking_defaults_json'))
                if not isinstance(tracking_defaults, dict):
                    raise ValueError()
            except (ValueError, TypeError) as exc:
                raise CsvParseError('invalid_tracking_defaults') from exc
        # Repeated object columns must agree, including explicit unknown vs known.
        metadata = (started_at, workout_name, parse_duration(col(row, COL_DURATION)),
                    _clean(col(row, COL_WORKOUT_NOTES)) or None, session_context)
        if not source_key:
            # Legacy/Strong may only populate notes/duration on the first row.
            metadata = (session_context,)
        if wkey in workout_metadata and workout_metadata[wkey] != metadata:
            raise CsvParseError('Contradictory workout context')
        workout_metadata[wkey] = metadata

        if wkey not in workouts:
            workouts[wkey] = ParsedWorkout(
                started_at=started_at,
                name=workout_name,
                import_key=('eurith:' + hashlib.sha256(source_key.encode()).hexdigest()) if source_key else _workout_key(started_at.isoformat(), workout_name),
                duration_seconds=parse_duration(col(row, COL_DURATION)),
                notes=_clean(col(row, COL_WORKOUT_NOTES)) or None,
                analytics_snapshot=session_context,
            )

        ekey = (wkey, ('source', instance_key) if instance_key else ('legacy', name_raw))
        metadata = (name_raw, _to_int(col(row, COL_EXERCISE_ID)),
                    _clean(col(row, COL_SUPERSET_GROUP)) or None, defaults, tracking_defaults)
        if not instance_key:
            metadata = (defaults, tracking_defaults)
        if ekey in exercise_metadata and exercise_metadata[ekey] != metadata:
            raise CsvParseError('Contradictory exercise context')
        exercise_metadata[ekey] = metadata
        if ekey not in exercises:
            exercise = ParsedExercise(
                name=name_raw,
                exercise_id=_to_int(col(row, COL_EXERCISE_ID)),
                superset_group=_clean(col(row, COL_SUPERSET_GROUP)) or None,
                analytics_load_defaults=defaults,
                tracking_defaults=tracking_defaults,
            )
            exercises[ekey] = exercise
            workouts[wkey].exercises.append(exercise)

        set_type = _clean(col(row, COL_SET_TYPE)).lower()
        if set_type not in VALID_SET_TYPES:
            set_type = "normal"

        # Наш Effort приоритетнее RPE: он точнее (RPE — производная от него).
        effort = _clean(col(row, COL_EFFORT)).lower() or None
        if not effort:
            effort = rpe_to_effort(_to_float(col(row, COL_RPE)))

        exercises[ekey].sets.append(
            ParsedSet(
                set_order=set_order,
                weight_kg=weight_kg,
                reps=reps,
                notes=_clean(col(row, COL_NOTES)) or None,
                effort_level=effort,
                set_type=set_type,
                is_completed=_to_bool(col(row, COL_COMPLETED), default=True),
                parent_set_order=_to_int(col(row, COL_PARENT_SET_ORDER)),
                superset_round=_to_int(col(row, COL_SUPERSET_ROUND)),
                analytics_load_snapshot=load,
                anomaly_review=review,
                performance_snapshot=performance,
                performance_revision=_to_int(col(row, 'performance_revision')) or 0,
                client_uuid=_clean(col(row, 'set_source_uuid')) or None,
            )
        )

    result.workouts = list(workouts.values())
    return result


_DATE_FORMATS = (
    DATE_FORMAT,  # 2020-12-30 18:51:52 — современный Strong
    "%Y-%m-%d %H:%M",
    "%Y-%m-%d",
    "%d.%m.%Y %H:%M:%S",
    "%d.%m.%Y %H:%M",
    "%d.%m.%Y",
)


def _parse_date(value: str) -> Optional[datetime]:
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None
