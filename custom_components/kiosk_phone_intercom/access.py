"""Authorization checks for phone entities.

EntityCategory.CONFIG is only a UI grouping, so configuration changes are
restricted to authenticated admins. A phone's own user may still use its
everyday controls (do not disturb, live announcements).
"""
from homeassistant.exceptions import Unauthorized


async def async_require_admin(entity, *, allow_owner=False):
    """Raise Unauthorized unless the calling user may change this entity."""
    context = getattr(entity, '_context', None)
    user_id = context.user_id if context else None
    user = await entity.hass.auth.async_get_user(user_id) if user_id else None
    owner_id = entity.entry.data.get('user_id')
    if (user and user.is_active
            and (user.is_admin or (allow_owner and user_id == owner_id))):
        return
    raise Unauthorized(user_id=user_id, entity_id=entity.entity_id)
