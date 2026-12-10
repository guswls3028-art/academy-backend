"""Compute and compare a read-only Django deletion census for the one reviewed case."""

from collections import defaultdict
from django.db.models import QuerySet
from django.db.models.deletion import Collector

from .admission import digest, require


class CensusCollector(Collector):
    def __init__(self, prior):
        super().__init__(using="default")
        self.prior = prior

    def can_fast_delete(self, *args, **kwargs):
        return False

    def _has_signal_listeners(self, model):
        return True

    def collect(self, objs, *args, **kwargs):
        if isinstance(objs, QuerySet):
            objs = objs.only("pk")
        return super().collect(objs, *args, **kwargs)

    def related_objects(self, related_model, related_fields, objs):
        found = super().related_objects(related_model, related_fields, objs).only("pk")
        prior_ids = self.prior.get(related_model)
        return found.exclude(pk__in=prior_ids) if prior_ids else found


def census(phases):
    deleted = defaultdict(set)
    changes = {}
    modified = defaultdict(set)
    for name, qs in phases:
        collector = CensusCollector(deleted)
        collector.collect(qs.only("pk"))
        require(not collector.fast_deletes, "unreviewed_fast_deletion")
        for model, rows in collector.data.items():
            if rows:
                deleted[model].update(row.pk for row in rows)
        for (field, value), batches in collector.field_updates.items():
            require(value is None, "unexpected_cascade_assignment")
            ids = set()
            for batch in batches:
                if isinstance(batch, QuerySet):
                    ids.update(batch.values_list("pk", flat=True))
                else:
                    ids.update(row.pk for row in batch)
            # Lock even empty SET_NULL relations. An insert after the last
            # census would otherwise lose its FK without changing delete counts.
            modified[field.model].update(ids)
            if ids:
                key = f"{name}:{field.model._meta.label}.{field.name}"
                changes[key] = (len(ids), digest(sorted(ids)))
    per_model = sorted((model._meta.label, (len(ids), digest(sorted(ids)))) for model, ids in deleted.items())
    return (
        deleted,
        modified,
        {
            "delete_rows": sum(len(ids) for ids in deleted.values()),
            "delete_ids_sha256": digest(per_model),
            "fk_updates_sha256": digest(changes),
        },
    )
