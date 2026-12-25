from django.db.models.signals import m2m_changed, post_delete, post_save
from django.dispatch import receiver

from .models import Content, ContentMeta, PreComProperty
from .services.precon_search_index import (
    sync_precon_for_content,
    sync_precon_search_fields,
)


@receiver(post_save, sender=Content)
def create_precom_property_for_content(sender, instance, raw=False, **kwargs):
    """Keep every manually-created pre-con Content record listable.

    The public pre-con endpoints query PreComProperty, not Content.  Creating
    the related row here avoids a second, easy-to-miss admin step.

    Skipped for raw saves (fixtures and loaddata):
    those bring their own PreComProperty row, and a second one would clash.
    """
    if raw:
        return
    if instance.content_type == Content.PROPERTY:
        PreComProperty.objects.get_or_create(content=instance)
        sync_precon_for_content(instance.pk)


@receiver(post_save, sender=PreComProperty)
def sync_precon_search_on_save(sender, instance, raw=False, **kwargs):
    """Structured admin fields (beds/baths/area) feed the max-range columns."""
    if raw:
        return
    sync_precon_search_fields(instance)


@receiver(post_save, sender=ContentMeta)
@receiver(post_delete, sender=ContentMeta)
def sync_precon_search_on_meta(sender, instance, **kwargs):
    sync_precon_for_content(instance.content_id)


@receiver(m2m_changed, sender=Content.taxonomies.through)
def sync_precon_search_on_taxonomy(sender, instance, action, reverse, pk_set, **kwargs):
    if action not in {"post_add", "post_remove", "post_clear"}:
        return
    if not reverse:
        sync_precon_for_content(instance.pk)
    elif pk_set:
        for content_id in pk_set:
            sync_precon_for_content(content_id)
