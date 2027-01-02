from lookout.adapters.web.routes.auth import router as auth_router
from lookout.adapters.web.routes.backup import router as backup_router
from lookout.adapters.web.routes.cameras import router as cameras_router
from lookout.adapters.web.routes.entities import router as entities_router
from lookout.adapters.web.routes.event_feedback import router as event_feedback_router
from lookout.adapters.web.routes.events import router as events_router
from lookout.adapters.web.routes.home_assistant import router as home_assistant_router
from lookout.adapters.web.routes.native import native_alias_router
from lookout.adapters.web.routes.native import router as native_router
from lookout.adapters.web.routes.providers import router as providers_router
from lookout.adapters.web.routes.recordings import router as recordings_router
from lookout.adapters.web.routes.saved_searches import router as saved_searches_router
from lookout.adapters.web.routes.settings import router as settings_router
from lookout.adapters.web.routes.setup import router as setup_router
from lookout.adapters.web.routes.storage import router as storage_router
from lookout.adapters.web.routes.story_corrections import router as story_corrections_router
from lookout.adapters.web.routes.system import reset_router, system_router
from lookout.adapters.web.routes.zones import router as zones_router

__all__ = [
    "auth_router",
    "backup_router",
    "cameras_router",
    "entities_router",
    "event_feedback_router",
    "events_router",
    "home_assistant_router",
    "native_alias_router",
    "native_router",
    "providers_router",
    "recordings_router",
    "reset_router",
    "saved_searches_router",
    "settings_router",
    "setup_router",
    "storage_router",
    "story_corrections_router",
    "system_router",
    "zones_router",
]
