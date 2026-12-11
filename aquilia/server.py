"""
AquiliaServer - Main server orchestrating all components with lifecycle management.

Fully integrated with Aquilary manifest-driven registry system.

Architecture v2 additions:
- HealthRegistry for centralized subsystem health tracking
- SubsystemInitializer protocol support for server decomposition
- Graceful shutdown with connection draining
- Auto-discovery engine integration
"""

import contextlib
import importlib
import logging
import os
from pathlib import Path
from typing import Any, cast

from aquilia import signing as _signing
from aquilia.aquilary import Aquilary, AquilaryRegistry, RegistryMode, RuntimeRegistry
from aquilia.asgi import ASGIAdapter
from aquilia.auth.integration.middleware import AquilAuthMiddleware

# Auth Integration
from aquilia.auth.manager import AuthManager
from aquilia.config import ConfigLoader
from aquilia.controller.compiler import CompiledRoute, ControllerCompiler
from aquilia.controller.engine import ControllerEngine
from aquilia.controller.factory import ControllerFactory
from aquilia.controller.metadata import RouteMetadata
from aquilia.controller.router import ControllerRouter
from aquilia.di import Container
from aquilia.di.providers import ValueProvider
from aquilia.effects import EffectRegistry
from aquilia.faults.core import Fault, FaultDomain
from aquilia.faults.domains import ConfigInvalidFault, ConfigMissingFault, ModelRegistrationFault, RoutingFault
from aquilia.faults.engine import FaultEngine, FaultMiddleware
from aquilia.health import HealthRegistry, HealthStatus, SubsystemStatus
from aquilia.inspector.config import InspectorConfig
from aquilia.inspector.di_listener import InspectorDiagnosticListener
from aquilia.inspector.fault_bridge import get_fault_listener
from aquilia.inspector.middleware import InspectorMiddleware
from aquilia.inspector.toolbar import ToolbarInjectionMiddleware
from aquilia.lifecycle import LifecycleCoordinator
from aquilia.mail.config import MailConfig
from aquilia.mail.di_providers import register_mail_providers
from aquilia.mail.service import MailService, set_mail_service
from aquilia.middleware.builtin.compression import CompressionMiddleware  # noqa: F401
from aquilia.middleware.builtin.effects import _DeferredEffectRegistry
from aquilia.middleware.builtin.exceptions import ExceptionMiddleware
from aquilia.middleware.builtin.rate_limit import (
    RateLimitMiddleware,
    RateLimitRule,
    ip_key_extractor,
    user_key_extractor,
)
from aquilia.middleware.builtin.request_id import RequestIdMiddleware
from aquilia.middleware.builtin.security import CORSMiddleware as EnhancedCORSMiddleware
from aquilia.middleware.builtin.security import (
    CSPMiddleware,
    CSPPolicy,
    CSRFMiddleware,
    HSTSMiddleware,
    HTTPSRedirectMiddleware,
    ProxyFixMiddleware,
    SecurityHeadersMiddleware,
)
from aquilia.middleware.builtin.security import csrf_token_func as _csrf_token_func
from aquilia.middleware.builtin.session import SessionMiddleware
from aquilia.middleware.builtin.static import StaticMiddleware
from aquilia.middleware.core.base import Middleware
from aquilia.middleware.core.priority import Priority
from aquilia.middleware.stack import MiddlewareStack
from aquilia.models.base import Model, ModelRegistry
from aquilia.patterns import PatternCompiler, parse_pattern
from aquilia.sessions import (
    ConcurrencyPolicy,
    CookieTransport,
    FileStore,
    HeaderTransport,
    MemoryStore,
    PersistencePolicy,
    SessionEngine,
    SessionPolicy,
    TransportPolicy,
)
from aquilia.sockets.adapters import InMemoryAdapter

# WebSockets
from aquilia.sockets.middleware import (
    MessageValidationMiddleware,
    SocketFaultMiddleware,
    SocketMiddleware,
    SocketMiddlewareStack,
    SocketRateLimitMiddleware,
)
from aquilia.sockets.runtime import AquilaSockets, SocketRouter
from aquilia.specula.config import SpeculaConfig
from aquilia.specula.controller import SpeculaController
from aquilia.specula.manifest import specula_route_table
from aquilia.specula.service import SpeculaService
from aquilia.storage.executor import shutdown_executor
from aquilia.tasks import MemoryBackend
from aquilia.templates import TemplateEngine
from aquilia.templates.di_providers import register_template_providers
from aquilia.templates.loader import TemplateLoader
from aquilia.templates.middleware import TemplateMiddleware

# Template Integration
from aquilia.typing.manifest import ManifestCollection
from aquilia.versioning.core import VERSION_NEUTRAL

# Middleware priorities are ascending = outer = executed first. Auth resolves the
# identity that identity-based rate-limit rules key on, so those rules must be
# registered strictly after it. Keep these two in lockstep.
_AUTH_PRIORITY = Priority.AUTH
_RATE_LIMIT_IDENTITY_PRIORITY = Priority.RATE_LIMIT_IDENTITY


class ServerRequestScopeMiddleware(Middleware):
    """Request scope middleware -- stores container refs and cleans up."""

    def __init__(self, runtime):
        self.runtime = runtime

    async def __call__(self, request, ctx, next_handler):
        request.state["di_container"] = ctx.container
        app_name = request.state.get("app_name", "default")
        app_container = self.runtime.di_containers.get(app_name)
        if app_container:
            request.state["app_container"] = app_container
        try:
            return await next_handler(request, ctx)
        finally:
            if ctx.container and hasattr(ctx.container, "shutdown"):
                await ctx.container.shutdown()


class AquiliaServer:
    """
    Main Aquilia server that orchestrates all components with lifecycle management.

    Integrates:
    - Aquilary registry for app discovery and validation
    - RuntimeRegistry for DI and route compilation
    - LifecycleCoordinator for startup/shutdown hooks
    - Controller-based routing with ControllerRouter
    - ASGI adapter for HTTP handling

    Architecture:
        Manifests → Aquilary → RuntimeRegistry → Controllers → ASGI
    """

    def __init__(
        self,
        manifests: ManifestCollection | None = None,
        config: ConfigLoader | None = None,
        mode: RegistryMode = RegistryMode.PROD,
        aquilary_registry: AquilaryRegistry | None = None,
        workspace_modules: dict[str, dict[str, Any]] | None = None,
        workspace_root: Path | str | None = None,
    ):
        """
        Initialize AquiliaServer with Aquilary registry.

        Args:
            manifests: List of manifest classes for app discovery
            config: Configuration loader
            mode: Registry mode (DEV, PROD, TEST)
            aquilary_registry: Pre-built AquilaryRegistry (advanced usage)
            workspace_modules: Module configs from workspace.py (route_prefix, etc.)
            workspace_root: Absolute path to workspace root directory
        """
        self.config = config or ConfigLoader()
        self.logger = logging.getLogger("aquilia.server")
        self.mode = mode
        self._workspace_modules = workspace_modules or {}
        self.workspace_root = Path(workspace_root) if workspace_root else None
        self.template_engine: Any | None = None

        # Bootstrap the signing engine from config so all subsystems
        # (sessions, CSRF, cache, activation links) share a consistent key.
        self._bootstrap_signing()

        # v2: Health registry for subsystem tracking
        self.health_registry = HealthRegistry()
        self._inflight_requests = 0
        self._accepting = True

        # Initialize fault engine
        self.fault_engine = FaultEngine(debug=self._is_debug())

        # Apply fault integration patches to subsystems (registry, DI)
        try:
            from aquilia.faults.integrations import patch_all_subsystems

            patch_all_subsystems()
        except Exception as e:
            self.logger.warning(f"Fault integration patches failed (non-fatal): {e}")

        # Build or use provided Aquilary registry
        if aquilary_registry is not None:
            self.aquilary = aquilary_registry
        else:
            if manifests is None:
                raise ConfigMissingFault(
                    key="manifests_or_aquilary_registry",
                )

            # Build Aquilary registry from manifests
            self.aquilary = Aquilary.from_manifests(
                manifests=manifests,
                config=self.config,
                mode=mode.value,
                workspace_modules=self._workspace_modules,
            )

        # Create runtime registry (lazy compilation phase)
        self.runtime = RuntimeRegistry.from_metadata(self.aquilary, self.config)

        # Activate DI runtime settings from the ``di`` config section before
        # any services register, so scope enforcement / parallel resolution /
        # diagnostics take effect for the whole boot.
        try:
            from aquilia.di.settings import DISettings, configure_di

            if hasattr(self.config, "get_di_config"):
                _di_cfg = self.config.get_di_config()
            elif hasattr(self.config, "get"):
                _di_cfg = self.config.get("di", None)
            else:
                _di_cfg = None
            configure_di(DISettings.from_mapping(_di_cfg))
        except Exception as _di_exc:
            self.logger.warning("Failed to apply DI settings; using defaults: %s", _di_exc)

        # CRITICAL: Register services immediately so DI containers are populated
        # before controller factory is created
        self.runtime._register_services()

        # Register EffectRegistry and FaultEngine in DI containers

        for container in self.runtime.di_containers.values():
            container.register(
                ValueProvider(
                    value=self.fault_engine,
                    token=FaultEngine,
                    scope="app",
                )
            )
            container.register(
                ValueProvider(
                    value=EffectRegistry(),
                    token=EffectRegistry,
                    scope="app",
                )
            )

        # Create lifecycle coordinator for app startup/shutdown hooks
        self.coordinator = LifecycleCoordinator(self.runtime, self.config)

        # Connect lifecycle events to fault observability
        def _lifecycle_fault_observer(event):
            if event.error:
                self.logger.error(
                    f"Lifecycle fault in phase {event.phase.value}: app={event.app_name}, error={event.error}"
                )

        self.coordinator.on_event(_lifecycle_fault_observer)

        # Initialize controller router and middleware
        self.controller_router = ControllerRouter()
        self.middleware_stack = MiddlewareStack()

        # Setup middleware (also initializes aquila_sockets)
        self._auth_settings: Any | None = None
        self._guard_pipeline: Any | None = None
        self._setup_middleware()

        # Get base DI container for controller factory
        base_container = self._get_base_container()

        # Create controller components

        self.controller_factory = ControllerFactory(app_container=base_container)
        self.controller_engine = ControllerEngine(
            self.controller_factory,
            fault_engine=self.fault_engine,
            effect_registry=None,  # Wired at startup after effects init
            guard_pipeline=getattr(self, "_guard_pipeline", None),
        )
        self.controller_compiler = ControllerCompiler()

        # Track startup state
        self._startup_complete = False
        self._startup_lock = None  # Will be created in async context
        self._admin_subsystems: Any | None = None  # Set at startup when admin is configured
        self._vectordb: Any | None = None  # VectorDBSubsystem, set at startup when configured
        self._database: Any | None = None

        # Create ASGI app with server reference for lifecycle management
        # Note: self.aquila_sockets is initialized in _setup_middleware()
        self.app = ASGIAdapter(
            controller_router=self.controller_router,
            controller_engine=self.controller_engine,
            socket_runtime=self.aquila_sockets,
            middleware_stack=self.middleware_stack,
            server=self,  # Pass server for lifecycle callbacks
        )

    def _get_base_container(self):
        """Get base DI container from runtime registry."""
        # Use first app's container as base, or create empty one
        if self.runtime.di_containers:
            return next(iter(self.runtime.di_containers.values()))

        # Fallback: create empty container

        return Container(scope="app")

    def _load_error_renderer(self):
        """Resolve the configured custom error renderer, if any.

        Reads ``integrations.fault_handling.error_renderer`` (a dotted
        import path set by ``FaultHandlingIntegration``) and imports it.
        A missing or broken path logs a warning and disables the hook --
        the default error envelope is always available.
        """
        fault_cfg = self.config.get("integrations", {}).get("fault_handling", {}) if hasattr(self.config, "get") else {}
        renderer_path = fault_cfg.get("error_renderer") if isinstance(fault_cfg, dict) else None
        if not renderer_path:
            return None
        try:
            module_path, attr = renderer_path.rsplit(".", 1)
            module = importlib.import_module(module_path)
            renderer = getattr(module, attr)
        except Exception as exc:
            self.logger.warning(
                "Could not import error_renderer %r: %s -- using the default error envelope.",
                renderer_path,
                exc,
            )
            return None
        if not callable(renderer):
            self.logger.warning("error_renderer %r is not callable -- using the default envelope.", renderer_path)
            return None
        return renderer

    def _setup_middleware(self):
        """Setup middleware stack from workspace config or built-in defaults.

        Resolution order:
        1. If ``middleware_chain`` is defined in workspace config, instantiate
           each middleware from its dotted path + kwargs.
        2. Otherwise, fall back to the hardcoded default stack (ExceptionMiddleware,
           RequestIdMiddleware) for backwards compatibility.

        Internal middleware (FaultMiddleware, request_scope) are ALWAYS
        registered regardless of user config -- they are framework plumbing,
        not user-facing middleware.
        """
        # ── Internal plumbing middleware (always registered) ─────────────
        self.middleware_stack.add(
            FaultMiddleware(self.fault_engine),
            scope="global",
            priority=Priority.FAULTS,
            name="faults",
        )

        self.middleware_stack.add(
            ServerRequestScopeMiddleware(self.runtime),
            scope="global",
            priority=Priority.REQUEST_SCOPE,
            name="request_scope",
        )

        # ── User-configurable middleware chain ───────────────────────────
        middleware_chain = self.config.get_middleware_config()

        if middleware_chain is not None:
            # Config-driven: instantiate each middleware from its path
            for entry in middleware_chain:
                mw_instance = self._instantiate_middleware(entry)
                if mw_instance is not None:
                    self.middleware_stack.add(
                        mw_instance,
                        scope=entry.get("scope", "global"),
                        priority=entry.get("priority", 50),
                        name=entry.get("name", "middleware"),
                    )
        else:
            # Legacy fallback: hardcoded defaults for backward compat

            self.middleware_stack.add(
                ExceptionMiddleware(
                    debug=self._is_debug(),
                    error_renderer=self._load_error_renderer(),
                ),
                scope="global",
                priority=Priority.EXCEPTION,
                name="exception",
            )
            self.middleware_stack.add(
                RequestIdMiddleware(),
                scope="global",
                priority=Priority.REQUEST_ID,
                name="request_id",
            )

        # Add session/auth middleware if enabled
        session_config = self.config.get_session_config()
        auth_config = self.config.get_auth_config()

        # AuthSettings is the single canonical view (normalized from every
        # supported config spelling — pyconfig flat attrs, nested loader
        # shape, env overrides).
        from aquilia.auth.config import AuthSettings

        auth_settings = AuthSettings.from_config(auth_config)
        self._auth_settings = auth_settings

        # Initialize SessionEngine if either Sessions or Auth is enabled.
        # Sessions are force-enabled ONLY when the session strategy is
        # actually in the backend list — a Bearer-only app (backends
        # ["token"] / ["jwt-stateless"]) must not get cookie machinery
        # mounted against its will.
        use_sessions = session_config.get("enabled", False)
        use_auth = auth_settings.enabled

        backends = auth_settings.backends
        # ``stateless = True`` swaps the stateful token strategy for the
        # stateless one (verified claims → principal, no identity lookup).
        if auth_settings.stateless:
            backends = [("jwt-stateless" if b in ("token", "jwt") else b) for b in backends]
        # Sessions are force-enabled ONLY when the session strategy is
        # explicitly listed (exact name / dotted path ending in
        # SessionBackend) — a Bearer-only app must not get cookie machinery.
        has_session = any(
            str(b) in ("session", "aquilia.auth.backends.SessionBackend", "aquilia.auth.backends.base.SessionBackend")
            for b in backends
        )
        if use_auth and has_session:
            use_sessions = True

        self._session_engine = None
        self._auth_manager = None

        if use_sessions:
            try:
                # Create session engine
                session_engine = self._create_session_engine(session_config)
                self._session_engine = session_engine
            except Exception as e:
                self.logger.error(f"Failed to create session engine: {e}", exc_info=True)
                self._session_engine = None

        # Try to set up auth if requested
        # Note: if session backend is active, session engine must have succeeded
        auth_initialized = False
        if use_auth:
            if not has_session or self._session_engine is not None:
                try:
                    # Create AuthManager
                    auth_manager = self._create_auth_manager(auth_settings)
                    self._auth_manager = auth_manager

                    # Add Unified Auth Middleware (handles both sessions and auth)
                    self.middleware_stack.add(
                        AquilAuthMiddleware(
                            session_engine=self._session_engine,
                            auth_manager=auth_manager,
                            require_auth=auth_settings.require_auth_by_default,
                            backends=backends,
                            fault_engine=self.fault_engine,
                            principal_factory=auth_manager.principal_builder,
                        ),
                        scope="global",
                        priority=_AUTH_PRIORITY,  # Replaces session middleware
                        name="auth",
                    )

                    from aquilia.auth.hashing import PasswordPolicy

                    policy_cfg = auth_config.get("security", {}).get("password_policy", {})
                    password_policy = (
                        PasswordPolicy.from_dict(policy_cfg) if isinstance(policy_cfg, dict) else PasswordPolicy()
                    )

                    for container in self.runtime.di_containers.values():
                        # Core manager
                        container.register(
                            ValueProvider(
                                token=AuthManager, value=auth_manager, scope="app", name="auth_manager_instance"
                            )
                        )
                        # Register sub-components so Services can use them
                        container.register(
                            ValueProvider(
                                value=auth_manager.identity_store,
                                token=type(auth_manager.identity_store),
                                scope="app",
                            )
                        )
                        container.register(
                            ValueProvider(
                                value=auth_manager.credential_store,
                                token=type(auth_manager.credential_store),
                                scope="app",
                            )
                        )
                        container.register(
                            ValueProvider(
                                value=auth_manager.token_manager, token="aquilia.auth.tokens.TokenManager", scope="app"
                            )
                        )
                        container.register(
                            ValueProvider(
                                value=auth_manager.password_hasher,
                                token="aquilia.auth.hashing.PasswordHasher",
                                scope="app",
                            )
                        )
                        container.register(
                            ValueProvider(
                                value=password_policy,
                                token=PasswordPolicy,
                                scope="app",
                            )
                        )

                    auth_initialized = True

                except Exception as e:
                    # Fail CLOSED outside dev/test: a misconfigured auth
                    # pipeline (insecure secret, unknown store type, bad
                    # principal_factory) must crash the boot rather than
                    # silently degrade to an unprotected server. Dev/test
                    # keep the lenient log-and-continue for ergonomics.
                    is_dev_mode = (
                        self.mode in (RegistryMode.DEV, RegistryMode.TEST)
                        or self.config.get("mode", "") in ("dev", "test")
                        or self._is_debug()
                    )
                    if not is_dev_mode:
                        raise
                    self.logger.error(
                        f"Failed to initialize auth system: {e}. Falling back to session-only middleware.",
                        exc_info=True,
                    )
                    self._auth_manager = None

        # Guard pipeline — global guards (NestJS APP_GUARD equivalent) plus,
        # when protect-by-default is on without the auth middleware, an
        # implicit AuthGuard so the default-deny posture still exists at the
        # route level (with @Public() exemptions).
        self._guard_pipeline = self._build_guard_pipeline(auth_settings, auth_initialized)

        # Session middleware and SessionEngine DI registration are gated on
        # the session ENGINE existing -- not on auth being enabled. Nesting
        # them inside `if use_auth:` meant an app with sessions enabled and
        # framework auth off (it manages its own tokens) never ran
        # SessionMiddleware and never registered the engine in DI: the admin
        # dashboard authenticated its login correctly, issued no session
        # cookie, and bounced between /admin/login and /admin/ forever.
        # AquilAuthMiddleware owns session handling when auth initialized,
        # so session-only middleware is skipped in that case.
        if not auth_initialized and self._session_engine is not None:
            self.middleware_stack.add(
                SessionMiddleware(self._session_engine),
                scope="global",
                priority=_AUTH_PRIORITY,
                name="session",
            )

        # Register SessionEngine in DI (if engine was created)
        if self._session_engine is not None:
            engine_provider = ValueProvider(
                token=SessionEngine, value=self._session_engine, scope="app", name="session_engine_instance"
            )

            for container in self.runtime.di_containers.values():
                container.register(engine_provider)

        # Add template engine integration
        template_config = self.config.get_template_config()
        use_templates = template_config.get("enabled", False)

        # Auto-enable if templates directory exists in root/modules or any app manifest has templates
        if not use_templates:
            root_dir = (
                getattr(self, "workspace_root", None)
                or getattr(self.config, "workspace_root", None)
                or getattr(self.config, "root_dir", None)
            )
            if not root_dir and hasattr(self, "aquilary") and hasattr(self.aquilary, "_workspace_root"):
                try:
                    root_dir = self.aquilary._workspace_root()
                except Exception:
                    pass

            check_path = (Path(root_dir) / "templates") if root_dir else Path("templates")
            if check_path.exists():
                use_templates = True
            elif hasattr(self, "aquilary"):
                for ctx in self.aquilary.app_contexts:
                    if hasattr(ctx.manifest, "templates") and ctx.manifest.templates and ctx.manifest.templates.enabled:
                        use_templates = True
                        break
                    manifest_src = getattr(ctx.manifest, "__source__", None)
                    if manifest_src and isinstance(manifest_src, str):
                        try:
                            if (Path(manifest_src).parent / "templates").exists():
                                use_templates = True
                                break
                        except Exception:
                            pass
                    mod_path = (
                        (Path(root_dir) / "modules" / ctx.name / "templates")
                        if root_dir
                        else (Path("modules") / ctx.name / "templates")
                    )
                    if mod_path.exists():
                        use_templates = True
                        break

        if use_templates:
            # Step 1: Initialize Engine with config

            search_paths = []

            # 1. Config paths
            root_dir = (
                getattr(self, "workspace_root", None)
                or getattr(self.config, "workspace_root", None)
                or getattr(self.config, "root_dir", None)
            )
            if not root_dir and hasattr(self, "aquilary") and hasattr(self.aquilary, "_workspace_root"):
                try:
                    root_dir = self.aquilary._workspace_root()
                except Exception:
                    pass
            if not root_dir and hasattr(self, "runtime") and getattr(self.runtime, "config", None):
                root_dir = getattr(self.runtime.config, "workspace_root", None) or getattr(
                    self.runtime.config, "root_dir", None
                )
            if not root_dir and hasattr(self.config, "modules_dir") and self.config.modules_dir:
                root_dir = Path(self.config.modules_dir).parent

            if template_config.get("search_paths"):
                for p in template_config["search_paths"]:
                    p_path = Path(p)
                    if not p_path.is_absolute() and root_dir:
                        p_path = Path(root_dir) / p
                    search_paths.append(p_path)

            # 2. Workspace root fallback
            if root_dir and (Path(root_dir) / "templates").exists():
                search_paths.append(Path(root_dir) / "templates")
            elif not root_dir and Path("templates").exists():
                search_paths.append(Path("templates"))

            # 3. Manifest paths (auto-discovery)
            if hasattr(self, "aquilary"):
                for ctx in self.aquilary.app_contexts:
                    # Try to derive path from manifest source
                    manifest_src = getattr(ctx.manifest, "__source__", None)

                    found_path = False
                    if manifest_src and isinstance(manifest_src, str):
                        try:
                            # Check if it looks like a path
                            src_path = Path(manifest_src)
                            if src_path.exists() or src_path.is_absolute():
                                app_template_dir = src_path.parent / "templates"
                                if app_template_dir.exists():
                                    search_paths.append(app_template_dir)
                                    found_path = True
                        except Exception:
                            pass

                    if not found_path:
                        # Fallback to convention: /modules/<name>/templates
                        base_mod = Path(root_dir) if root_dir else Path(".")
                        convention_path = base_mod / "modules" / ctx.name / "templates"
                        if convention_path.exists():
                            search_paths.append(convention_path)

            # Deduplicate
            search_paths = list(dict.fromkeys(search_paths))

            # Register loader with discovered paths
            loader = TemplateLoader(search_paths=search_paths)

            # Create engine with production/dev settings based on config
            self.template_engine = TemplateEngine(
                loader=loader,
                bytecode_cache=None if template_config.get("cache") == "none" else None,
            )

            # Register providers for each container
            for container in self.runtime.di_containers.values():
                register_template_providers(container, engine=self.template_engine)

            # Register middleware
            self.middleware_stack.add(
                TemplateMiddleware(
                    url_for=self.controller_router.url_for,
                    config=self.config,
                    static_url_prefix=self._get_static_prefix(),
                    engine=self.template_engine,
                ),
                scope="global",
                priority=Priority.TEMPLATES,  # Processed after Auth/Session
                name="templates",
            )

        # ── Versioning subsystem ─────────────────────────────────────────
        self._setup_versioning()

        # ── Mail subsystem ───────────────────────────────────────────────
        self._setup_mail()

        # ── Cache subsystem ──────────────────────────────────────────────
        self._setup_cache()

        # ── Storage subsystem ────────────────────────────────────────────
        self._setup_storage()

        # ── Filesystem subsystem ─────────────────────────────────────────
        self._setup_filesystem()

        # ── I18n subsystem ───────────────────────────────────────────────
        self._setup_i18n()

        # ── Tasks subsystem ──────────────────────────────────────────────
        self._setup_tasks()

        # ── Error Tracker subsystem ──────────────────────────────────────
        self._setup_error_tracker()

        # ── Security & Infrastructure Middleware ──────────────────────────
        self._setup_security_middleware()

        # Initialize WebSockets with DI container factory for per-connection scopes
        self.socket_router = SocketRouter()

        async def _socket_container_factory(request=None, app_name: str = "default"):
            """Create request-scoped DI container for WebSocket connections.

            This factory is called by the socket runtime during handshake.
            It accepts an optional request object (for extracting app context)
            and returns a request-scoped child DI container.
            """
            # If request has app_name in state, use it for more precise scoping
            if request and hasattr(request, "state"):
                req_app = request.state.get("app_name")
                if req_app:
                    app_name = req_app

            app_container = self.runtime.di_containers.get(app_name)
            if not app_container and self.runtime.di_containers:
                # Fallback to first available container
                app_container = next(iter(self.runtime.di_containers.values()))

            if app_container and hasattr(app_container, "create_request_scope"):
                return app_container.create_request_scope()

            # Fallback: create a minimal container

            return Container(scope="request")

        # Resolve the inspector before the socket stack is built: the socket
        # stack copies ``middleware_stack.traced`` at construction time, so
        # deciding this afterwards would leave WebSocket middleware untraced
        # even with the inspector on.
        inspector_config, inspector_enabled = self._resolve_inspector()
        if inspector_enabled:
            # Attach the tracing instrument so each middleware records a span in
            # the inspector's swimlane. Off by default: when no trace is active
            # the instrument costs one lookup per middleware and no timing.
            self.middleware_stack.traced = True

        self.aquila_sockets = AquilaSockets(
            router=self.socket_router,
            adapter=InMemoryAdapter(),
            container_factory=_socket_container_factory,
            auth_manager=self._auth_manager,
            session_engine=self._session_engine,
            middleware_stack=self._setup_socket_middleware(),
        )

        # Register app-specific middlewares from Aquilary manifest
        if hasattr(self, "aquilary"):
            for ctx in self.aquilary.app_contexts:
                for mw_config in ctx.middlewares:
                    try:
                        self._register_app_middleware(mw_config)
                    except Exception as e:
                        self.logger.error(f"Failed to register middleware from app {ctx.name}: {e}")

        # Setup Request Inspector Middleware and listeners if enabled

        if inspector_enabled:
            self.middleware_stack.add(
                InspectorMiddleware(inspector_config),
                scope="global",
                priority=Priority.INSPECTOR,
                name="inspector",
            )

            self.middleware_stack.add(
                ToolbarInjectionMiddleware(inspector_config),
                scope="global",
                priority=Priority.INSPECTOR_TOOLBAR,
                name="inspector_toolbar",
            )

            di_listener = InspectorDiagnosticListener()
            for container in self.runtime.di_containers.values():
                container.add_diagnostic_listener(di_listener)

            fault_listener = get_fault_listener(inspector_config)
            self.fault_engine.on_fault(fault_listener)

    def _resolve_inspector(self) -> tuple[InspectorConfig, bool]:
        """Read the inspector config and decide whether it is enabled.

        Split out of ``_setup_middleware`` so the answer is available before the
        socket stack is constructed — it snapshots ``traced`` at build time.
        """
        if hasattr(self.config, "get_inspector_config"):
            inspector_dict = self.config.get_inspector_config()
        else:
            inspector_dict = self.config.get("inspector", {}) if hasattr(self.config, "get") else {}
        config = InspectorConfig.from_dict(inspector_dict)

        has_config = self.config.has_subsystem("inspector") if hasattr(self.config, "has_subsystem") else False
        if not has_config:
            return config, False

        enabled = config.enabled
        if enabled is None:
            enabled = self._is_debug()
        if config.force_enable_in_prod:
            enabled = True
        return config, bool(enabled)

    def _setup_socket_middleware(self) -> SocketMiddlewareStack:
        """Build the WebSocket middleware stack from workspace config.

        Separate from ``_setup_middleware`` because HTTP middleware does not run
        on the WebSocket path: the signatures differ (``(envelope, ctx, next)``
        vs ``(request, ctx, next)``) and so do the lifecycles. Sharing one stack
        would mean every middleware had to handle both, which is why the two are
        kept apart. What *is* shared is the enforcement math — the socket rate
        limiter uses the same token bucket as the HTTP one.

        ``SocketFaultMiddleware`` is always registered, as framework plumbing:
        without it a fault raised in an event handler is logged and the client is
        told nothing. This mirrors ``FaultMiddleware`` always being registered on
        the HTTP side.
        """
        stack = SocketMiddlewareStack(traced=self.middleware_stack.traced)

        # ── Framework plumbing (always registered) ───────────────────────
        stack.add(
            SocketFaultMiddleware(debug=self._is_debug()),
            scope="global",
            priority=2,
            name="socket_faults",
        )

        # ── User-configurable chain ──────────────────────────────────────
        chain = None
        if hasattr(self.config, "get_socket_middleware_config"):
            chain = self.config.get_socket_middleware_config()

        if chain:
            for entry in chain:
                # Already registered above; skip a duplicate from the preset
                # rather than tripping the priority-collision warning.
                if entry.get("path", "").rsplit(".", 1)[-1] == "SocketFaultMiddleware":
                    continue
                mw = self._instantiate_middleware(entry, base_class=SocketMiddleware)
                if mw is not None:
                    stack.add(
                        mw,
                        scope=entry.get("scope", "global"),
                        priority=entry.get("priority", 50),
                        name=entry.get("name", "socket_middleware"),
                    )

        # ── Per-app chains from manifests ────────────────────────────────
        if hasattr(self, "aquilary"):
            for ctx in self.aquilary.app_contexts:
                for mw_config in getattr(ctx.manifest, "socket_middleware", None) or ():
                    try:
                        self._register_app_socket_middleware(stack, mw_config)
                    except Exception as e:
                        self.logger.error(
                            "Failed to register socket middleware from app %s: %s",
                            ctx.name,
                            e,
                        )

        return stack

    def _register_app_socket_middleware(self, stack: SocketMiddlewareStack, mw_config: Any) -> None:
        """Register one manifest-declared socket middleware onto *stack*."""
        if isinstance(mw_config, dict):
            class_path = mw_config.get("class_path") or mw_config.get("path")
            scope = mw_config.get("scope", "global")
            priority = mw_config.get("priority", 50)
            config = mw_config.get("config") or mw_config.get("kwargs") or {}
            name = mw_config.get("name")
        else:
            class_path = getattr(mw_config, "class_path", None)
            scope = getattr(mw_config, "scope", "global")
            priority = getattr(mw_config, "priority", 50)
            config = getattr(mw_config, "config", None) or {}
            name = getattr(mw_config, "name", None)

        if not class_path:
            return

        mw = self._instantiate_middleware(
            {"path": class_path.replace(":", "."), "kwargs": config},
            base_class=SocketMiddleware,
        )
        if mw is not None:
            stack.add(mw, scope=scope, priority=priority, name=name or type(mw).__name__)

    def _register_app_middleware(self, mw_config: Any):
        """Register application middleware from config."""

        # Extract config details
        # Handle both dict and object (MiddlewareConfig)
        if isinstance(mw_config, dict):
            class_path = mw_config.get("class_path") or mw_config.get("path")
            scope = mw_config.get("scope", "global")
            priority = mw_config.get("priority", 50)
            config = mw_config.get("config", {})
            name = mw_config.get("name")
        else:
            class_path = getattr(mw_config, "class_path", None)
            scope = getattr(mw_config, "scope", "global")
            priority = getattr(mw_config, "priority", 50)
            config = getattr(mw_config, "config", {})
            name = getattr(mw_config, "name", None)

        if not class_path:
            return

        # Validate class_path to prevent arbitrary code loading
        if not isinstance(class_path, str) or not all(
            part.isidentifier() for part in class_path.replace(":", ".").split(".")
        ):
            self.logger.warning(
                "Invalid middleware class_path '%s' -- must be dotted Python identifiers",
                class_path,
            )
            return

        # Import class
        if ":" in class_path:
            module_path, class_name = class_path.split(":", 1)
        else:
            module_path, class_name = class_path.rsplit(".", 1)

        module = importlib.import_module(module_path)
        mw_class = getattr(module, class_name)

        # Instantiate
        # Some middlewares take config in __init__, others don't.
        # We try to pass kwargs if config exists
        try:
            instance = mw_class(**config) if config else mw_class()
        except TypeError:
            # Fallback for no-arg init
            instance = mw_class()

        # Register
        self.middleware_stack.add(
            instance,
            scope=scope,
            priority=priority,
            name=name or class_name,
        )

    def _get_static_prefix(self) -> str:
        """Get the static URL prefix from config or default."""
        static_config = self.config.get("integrations.static_files", {})
        if static_config:
            dirs = static_config.get("directories", {})
            if dirs:
                return cast(str, next(iter(dirs)))
        return "/static"

    def _discover_module_static_dirs(self) -> dict:
        """
        Auto-discover static/ directories inside loaded modules.

        Scans each module's package directory for a ``static/`` subdirectory.  Found directories
        are grouped under the configured static URL prefix so that
        ``{{ static('js/chat.js') }}`` resolves correctly regardless of
        which module owns the file.

        Returns:
            Dict mapping URL prefix → list of filesystem paths for every
            discovered module static directory.
        """

        # Group all discovered dirs under the static prefix
        static_prefix = self._get_static_prefix()  # e.g. "/static"
        discovered: list = []
        seen_packages: set = set()

        for ctx in self.runtime.meta.app_contexts:
            # Derive module package from any registered import path.
            # Controller paths look like "modules.chat.controllers:ChatController"
            # Items may be strings OR ServiceConfig/dataclass objects.
            raw_paths = list(ctx.controllers) + list(ctx.services)
            import_paths = []
            for item in raw_paths:
                if isinstance(item, str):
                    import_paths.append(item)
                elif hasattr(item, "class_path"):
                    import_paths.append(item.class_path)
                else:
                    # ARCH-16: Skip unknown types instead of str() which
                    # could produce garbage import paths.
                    continue

            for import_path in import_paths:
                mod_dotted = import_path.split(":", 1)[0] if ":" in import_path else import_path.rsplit(".", 1)[0]

                # Go one level up to get the package dir (modules.chat)
                pkg_dotted = mod_dotted.rsplit(".", 1)[0] if "." in mod_dotted else mod_dotted

                if pkg_dotted in seen_packages:
                    continue
                seen_packages.add(pkg_dotted)

                try:
                    pkg = importlib.import_module(pkg_dotted)
                except ImportError:
                    continue

                pkg_dir = Path(pkg.__file__).parent if hasattr(pkg, "__file__") and pkg.__file__ else None
                if pkg_dir is None:
                    continue

                static_dir = pkg_dir / "static"
                if static_dir.is_dir():
                    resolved = str(static_dir.resolve())
                    discovered.append(resolved)

        if discovered:
            return {static_prefix: discovered}
        return {}

    def _setup_security_middleware(self):
        """
        Wire security configuration to actual middleware instances.

        Reads from:
        - self.config["security"]  (set by Workspace.security())
        - self.config["integrations"]["static_files"]
        - self.config["integrations"]["cors"]
        - self.config["integrations"]["csp"]
        - self.config["integrations"]["rate_limit"]

        Ordering is load-bearing for the security controls, not cosmetic:
        ``ProxyFixMiddleware`` must precede anything IP-dependent, and
        ``CSRFMiddleware`` must follow the auth middleware whose session it
        reads. Those constraints live with the values in
        :class:`aquilia.middleware.core.priority.Priority` — the table that
        used to be duplicated here went stale every time a call site moved.
        """
        security_config = self.config.get("security", {})
        integrations = self.config.get("integrations", {})

        # ── Proxy Fix (priority 3) ───────────────────────────────────────
        if security_config.get("proxy_fix"):
            proxy_cfg = security_config.get("proxy_fix_config", {})
            if isinstance(proxy_cfg, bool):
                proxy_cfg = {}
            mw = ProxyFixMiddleware(
                trusted_proxies=proxy_cfg.get("trusted_proxies"),
                x_for=proxy_cfg.get("x_for", 1),
                x_proto=proxy_cfg.get("x_proto", 1),
                x_host=proxy_cfg.get("x_host", 1),
                x_port=proxy_cfg.get("x_port", 0),
            )
            self.middleware_stack.add(mw, scope="global", priority=Priority.PROXY_FIX, name="proxy_fix")

        # ── HTTPS Redirect (priority 4) ──────────────────────────────────
        if security_config.get("https_redirect"):
            https_cfg = security_config.get("https_redirect_config", {})
            if isinstance(https_cfg, bool):
                https_cfg = {}
            mw = HTTPSRedirectMiddleware(
                redirect_status=https_cfg.get("redirect_status", 301),
                exclude_paths=https_cfg.get("exclude_paths"),
                exclude_hosts=https_cfg.get("exclude_hosts"),
            )
            self.middleware_stack.add(mw, scope="global", priority=Priority.HTTPS_REDIRECT, name="https_redirect")

        # ── Static Files (priority 6) ────────────────────────────────────
        static_config = integrations.get("static_files", {})
        if static_config.get("enabled"):
            # Explicitly configured directories
            directories = dict(static_config.get("directories", {"/static": "static"}))

            # Auto-discover static/ dirs inside loaded modules
            module_static_dirs = self._discover_module_static_dirs()

            # Only register StaticMiddleware if there are actual directories to serve.
            # This avoids the trie lookup overhead on every request when no static
            # files exist.
            all_dirs = {**directories, **module_static_dirs}
            if all_dirs:
                mw = StaticMiddleware(
                    directories=directories,
                    cache_max_age=static_config.get("cache_max_age", 86400),
                    immutable=static_config.get("immutable", False),
                    etag=static_config.get("etag", True),
                    gzip=static_config.get("gzip", True),
                    brotli=static_config.get("brotli", True),
                    memory_cache=static_config.get("memory_cache", True),
                    html5_history=static_config.get("html5_history", False),
                    extra_directories=module_static_dirs,
                )
                self.middleware_stack.add(mw, scope="global", priority=Priority.STATIC, name="static_files")
                self._static_middleware = mw

        # ── Security Headers / Helmet (priority 7) ───────────────────────
        if security_config.get("helmet_enabled", False):
            helmet_cfg = security_config.get("helmet_config", {})
            if isinstance(helmet_cfg, bool):
                helmet_cfg = {}
            mw = SecurityHeadersMiddleware(
                frame_options=helmet_cfg.get("frame_options", "DENY"),
                referrer_policy=helmet_cfg.get("referrer_policy", "strict-origin-when-cross-origin"),
                permissions_policy=helmet_cfg.get("permissions_policy"),
                cross_origin_opener_policy=helmet_cfg.get("cross_origin_opener_policy", "same-origin"),
                cross_origin_resource_policy=helmet_cfg.get("cross_origin_resource_policy", "same-origin"),
                content_type_nosniff=helmet_cfg.get("content_type_nosniff", True),
                remove_server_header=helmet_cfg.get("remove_server_header", True),
            )
            self.middleware_stack.add(mw, scope="global", priority=Priority.SECURITY_HEADERS, name="security_headers")

        # ── HSTS (priority 8) ────────────────────────────────────────────
        if security_config.get("hsts", False):
            hsts_cfg = security_config.get("hsts_config", {})
            if isinstance(hsts_cfg, bool):
                hsts_cfg = {}
            mw = HSTSMiddleware(
                max_age=hsts_cfg.get("max_age", 31536000),
                include_subdomains=hsts_cfg.get("include_subdomains", True),
                preload=hsts_cfg.get("preload", False),
            )
            self.middleware_stack.add(mw, scope="global", priority=Priority.HSTS, name="hsts")

        # ── CSP (priority 9) ─────────────────────────────────────────────
        csp_config = security_config.get("csp") or integrations.get("csp", {})
        if csp_config and csp_config.get("enabled"):
            policy_dict = csp_config.get("policy")
            if policy_dict:
                policy = CSPPolicy(directives=policy_dict)
            else:
                preset = csp_config.get("preset", "strict")
                policy = CSPPolicy.strict() if preset == "strict" else CSPPolicy.relaxed()
            mw = CSPMiddleware(
                policy=policy,
                report_only=csp_config.get("report_only", False),
                nonce=csp_config.get("nonce", True),
            )
            self.middleware_stack.add(mw, scope="global", priority=Priority.CSP, name="csp")

        # ── CORS (priority 11) ───────────────────────────────────────────
        cors_config = security_config.get("cors") or integrations.get("cors", {})
        if security_config.get("cors_enabled") or (cors_config and cors_config.get("enabled")):
            if cors_config and cors_config.get("enabled"):
                mw = EnhancedCORSMiddleware(
                    allow_origins=cors_config.get("allow_origins", ["*"]),
                    allow_methods=cors_config.get("allow_methods"),
                    allow_headers=cors_config.get("allow_headers"),
                    expose_headers=cors_config.get("expose_headers"),
                    allow_credentials=cors_config.get("allow_credentials", False),
                    max_age=cors_config.get("max_age", 600),
                    allow_origin_regex=cors_config.get("allow_origin_regex"),
                )
            else:
                # Simple flag -- use permissive defaults
                mw = EnhancedCORSMiddleware(allow_origins=["*"])
            self.middleware_stack.add(mw, scope="global", priority=Priority.CORS, name="cors")

        # ── CSRF Protection (priority 20) ────────────────────────────────
        # Must run AFTER session/auth middleware (priority 15) so session
        # is available for CSRF token storage and validation.  Priority 20
        # places it between session/auth (15) and i18n (24).
        if security_config.get("csrf_protection"):
            csrf_cfg = security_config.get("csrf_config", {})
            if isinstance(csrf_cfg, bool):
                csrf_cfg = {}
            mw = CSRFMiddleware(
                secret_key=csrf_cfg.get("secret_key"),
                token_length=csrf_cfg.get("token_length", 32),
                header_name=csrf_cfg.get("header_name", "X-CSRF-Token"),
                field_name=csrf_cfg.get("field_name", "_csrf_token"),
                cookie_name=csrf_cfg.get("cookie_name", "_csrf_cookie"),
                cookie_path=csrf_cfg.get("cookie_path", "/"),
                cookie_domain=csrf_cfg.get("cookie_domain"),
                cookie_secure=csrf_cfg.get("cookie_secure", False),
                cookie_samesite=csrf_cfg.get("cookie_samesite", "Lax"),
                cookie_httponly=csrf_cfg.get("cookie_httponly", False),
                cookie_max_age=csrf_cfg.get("cookie_max_age", 3600),
                exempt_paths=csrf_cfg.get("exempt_paths"),
                exempt_content_types=csrf_cfg.get("exempt_content_types"),
                trust_ajax=csrf_cfg.get("trust_ajax", True),
                rotate_token=csrf_cfg.get("rotate_token", False),
                failure_status=csrf_cfg.get("failure_status", 403),
            )
            self.middleware_stack.add(mw, scope="global", priority=Priority.CSRF, name="csrf")

            # Wire CSRF token function into TemplateMiddleware if present
            self._csrf_token_func = _csrf_token_func

        # ── Rate Limiting (priority 12 for IP rules, 16 for identity rules) ──
        rl_config = security_config.get("rate_limit") or integrations.get("rate_limit", {})
        if security_config.get("rate_limiting") or (rl_config and rl_config.get("enabled")):
            rules = []
            if rl_config and rl_config.get("enabled"):
                key_func = user_key_extractor if rl_config.get("per_user") else ip_key_extractor
                rules.append(
                    RateLimitRule(
                        limit=rl_config.get("limit", 100),
                        window=rl_config.get("window", 60),
                        algorithm=rl_config.get("algorithm", "sliding_window"),
                        key_func=key_func,
                        burst=rl_config.get("burst"),
                    )
                )
                exempt = rl_config.get("exempt_paths")
            else:
                rules.append(RateLimitRule(limit=100, window=60))
                exempt = None

            # Identity-based rules must run *after* the auth middleware (priority
            # 15) or their key extractor sees no identity and the rule silently
            # never applies. IP-based rules stay early, so anonymous abuse is
            # rejected before paying for auth resolution.
            identity_rules = [r for r in rules if r.requires_identity]
            anon_rules = [r for r in rules if not r.requires_identity]

            for group, priority, name in (
                (anon_rules, Priority.RATE_LIMIT_ANON, "rate_limit"),
                (identity_rules, _RATE_LIMIT_IDENTITY_PRIORITY, "rate_limit_identity"),
            ):
                if not group:
                    continue
                self.middleware_stack.add(
                    RateLimitMiddleware(rules=group, exempt_paths=exempt),
                    scope="global",
                    priority=priority,
                    name=name,
                )

    def _is_debug(self) -> bool:
        """Check if debug mode is enabled.

        Checks multiple locations for the debug flag:
        1. Top-level ``debug`` key (set by generated runtime/app.py)
        2. ``server.debug`` (env config convention)
        3. ``AQUILIA_ENV`` environment variable (``dev`` implies debug)
        """
        if self.config.get("debug", False):
            return True
        if self.config.get("server.debug", False):
            return True
        import os

        return os.environ.get("AQUILIA_ENV", "").lower() == "dev"

    # ── middleware instantiation ─────────────────────────────────────
    def _instantiate_middleware(self, entry: dict, *, base_class: type | None = None):
        """Resolve a middleware entry dict into a live middleware instance.

        *entry* is a dict produced by ``Integration.middleware.Entry.to_dict()``
        with keys ``path``, ``priority``, ``scope``, ``name``, and ``kwargs``.

        Special-case handling:
        - ``ExceptionMiddleware``: if the caller did not supply an explicit
          ``debug`` kwarg the current server debug state is injected
          automatically so dev/prod behaviour is always correct.
        - ``SocketFaultMiddleware``: same treatment, for the same reason.

        Args:
            entry: The serialised middleware entry.
            base_class: When given, the instantiated object must be an instance
                of it. Lets the HTTP and socket chains share this loader while
                still rejecting a middleware pointed at the wrong subsystem —
                otherwise an HTTP middleware in a socket chain fails later, at
                first message, with a far less obvious error.

        Returns ``None`` (with a warning log) when the class cannot be
        imported or instantiated -- the server continues booting without
        that middleware rather than crashing.
        """
        class_path = entry.get("path", "")
        kwargs = dict(entry.get("kwargs", {}))

        try:
            module_path, class_name = class_path.rsplit(".", 1)

            module = importlib.import_module(module_path)
            cls = getattr(module, class_name)
        except Exception as exc:
            self.logger.warning(
                "Could not import middleware '%s': %s -- skipping",
                class_path,
                exc,
            )
            return None

        # Auto-inject debug flag for exception-rendering middleware when not explicit
        if class_name in ("ExceptionMiddleware", "SocketFaultMiddleware") and "debug" not in kwargs:
            kwargs["debug"] = self._is_debug()

        # Auto-inject the configured error renderer so a FaultHandlingIntegration
        # customizes the config-driven chain's exception middleware too.
        if class_name == "ExceptionMiddleware" and "error_renderer" not in kwargs:
            renderer = self._load_error_renderer()
            if renderer is not None:
                kwargs["error_renderer"] = renderer

        # Auto-inject effect_registry for EffectMiddleware / FlowContextMiddleware when not explicit
        if class_name in ("EffectMiddleware", "FlowContextMiddleware") and "effect_registry" not in kwargs:
            # Use a deferred proxy so the middleware always sees the live, fully-
            # populated registry (built during on_startup) rather than the empty
            # placeholder registered at server.__init__() time.
            server_ref = self

            def _get_registry():
                return getattr(server_ref, "_effect_registry", None)

            kwargs["effect_registry"] = _DeferredEffectRegistry(_get_registry)

        try:
            instance = cls(**kwargs)
        except Exception as exc:
            self.logger.warning(
                "Could not instantiate middleware '%s': %s -- skipping",
                class_path,
                exc,
            )
            return None

        if base_class is not None and not isinstance(instance, base_class):
            self.logger.warning(
                "Middleware '%s' is not a %s -- skipping. HTTP and WebSocket middleware "
                "are separate hierarchies; check which chain this entry belongs in.",
                class_path,
                base_class.__name__,
            )
            return None

        return instance

    def _setup_versioning(self):
        """
        Initialize the API versioning subsystem from workspace config.

        Reads ``Integration.versioning()`` configuration, builds a
        :class:`VersionStrategy` orchestrator (resolver → parser → graph →
        negotiator → sunset enforcer), and registers the
        :class:`VersionMiddleware` at **priority 5** — after faults (2)
        and request-scope (5), before security middleware (3-12).

        The strategy object is stored on ``self._version_strategy`` so the
        controller loading phase can register per-controller and per-route
        version bindings into the compile-time version graph.

        If versioning is not configured, the subsystem is silently skipped.
        """
        versioning_config = self.config.get("integrations.versioning", {})
        if not versioning_config:
            versioning_config = self.config.get("versioning", {})
        if not versioning_config or not versioning_config.get("enabled", False):
            self._version_strategy = None
            return

        try:
            from datetime import timedelta

            from aquilia.versioning.middleware import VersionMiddleware
            from aquilia.versioning.strategy import VersionConfig, VersionStrategy
            from aquilia.versioning.sunset import SunsetPolicy

            # Build SunsetPolicy from config if provided
            sunset_policy = None
            sp_cfg = versioning_config.get("sunset_policy", {})
            if sp_cfg:
                if isinstance(sp_cfg, SunsetPolicy):
                    sunset_policy = sp_cfg
                elif isinstance(sp_cfg, dict):
                    sunset_policy = SunsetPolicy(
                        warn_header=sp_cfg.get("warn_header", True),
                        grace_period=timedelta(
                            days=sp_cfg.get("grace_period_days", 180),
                        ),
                        enforce_sunset=sp_cfg.get("enforce_sunset", True),
                        enforce_retired=sp_cfg.get("enforce_retired", True),
                        gradual_rejection_percent=sp_cfg.get(
                            "gradual_rejection_percent",
                            0,
                        ),
                        migration_url_template=sp_cfg.get(
                            "migration_url_template",
                            None,
                        ),
                    )

            # Build VersionConfig dataclass from workspace config dict
            config = VersionConfig(
                strategy=versioning_config.get("strategy", "header"),
                versions=versioning_config.get("versions", []),
                default_version=versioning_config.get("default_version"),
                require_version=versioning_config.get("require_version", False),
                header_name=versioning_config.get(
                    "header_name",
                    "X-API-Version",
                ),
                query_param=versioning_config.get("query_param", "api_version"),
                url_prefix=versioning_config.get("url_prefix", "v"),
                url_segment_index=versioning_config.get(
                    "url_segment_index",
                    0,
                ),
                url_position=versioning_config.get("url_position") or versioning_config.get("position") or "before",
                strip_version_from_path=versioning_config.get(
                    "strip_version_from_path",
                    True,
                ),
                media_type_param=versioning_config.get(
                    "media_type_param",
                    "version",
                ),
                channels=versioning_config.get("channels", {}),
                channel_header=versioning_config.get(
                    "channel_header",
                    "X-API-Channel",
                ),
                channel_query_param=versioning_config.get(
                    "channel_query_param",
                    "api_channel",
                ),
                negotiation_mode=versioning_config.get(
                    "negotiation_mode",
                    "exact",
                ),
                sunset_policy=sunset_policy,
                sunset_schedules=versioning_config.get(
                    "sunset_schedules",
                    {},
                ),
                include_version_header=versioning_config.get(
                    "include_version_header",
                    True,
                ),
                response_header_name=versioning_config.get(
                    "response_header_name",
                    "X-API-Version",
                ),
                include_supported_versions_header=versioning_config.get(
                    "include_supported_versions_header",
                    True,
                ),
                supported_versions_header=versioning_config.get(
                    "supported_versions_header",
                    "X-API-Supported-Versions",
                ),
                neutral_paths=versioning_config.get(
                    "neutral_paths",
                    [
                        "/_health",
                        "/specula",
                        "/specula/spec.json",
                    ],
                ),
            )

            # Build central strategy orchestrator
            strategy = VersionStrategy(config)
            strategy._workspace_modules = getattr(self, "_workspace_modules", {})

            # Extract manifest-level versioning overrides
            module_overrides = {}
            module_strategies = {}
            if hasattr(self, "runtime") and self.runtime and hasattr(self.runtime, "meta") and self.runtime.meta:
                for app_ctx in getattr(self.runtime.meta, "app_contexts", []):
                    if app_ctx.manifest and hasattr(app_ctx.manifest, "versioning"):
                        mv_raw = app_ctx.manifest.versioning
                        if mv_raw is not None:
                            mv_dict = mv_raw.to_dict() if hasattr(mv_raw, "to_dict") else dict(mv_raw)
                            module_overrides[app_ctx.name] = mv_dict

                            # If versioning is enabled for this module, merge and build a local VersionStrategy
                            if mv_dict.get("enabled", True):
                                merged_dict = config.to_dict()
                                if "position" in mv_dict and mv_dict["position"] is not None:
                                    mv_dict["url_position"] = mv_dict["position"]

                                for k, v in mv_dict.items():
                                    if v is not None and k not in ("enabled", "auto_version_unmarked", "position"):
                                        merged_dict[k] = v

                                from aquilia.versioning.strategy import VersionConfig, VersionStrategy

                                local_cfg = VersionConfig(**merged_dict)
                                local_strat = VersionStrategy(local_cfg)
                                module_strategies[app_ctx.name] = local_strat

            strategy._module_versioning_overrides = module_overrides
            strategy._module_strategies = module_strategies

            self._version_strategy = strategy

            # Register versioning middleware at priority 5
            # After faults (2), aligned with request-scope, before security (3+)
            mw = VersionMiddleware(strategy)
            self.middleware_stack.add(
                mw,
                scope="global",
                priority=Priority.VERSIONING,
                name="versioning",
            )

        except Exception as e:
            self.logger.error(
                "Failed to initialize versioning subsystem: %s",
                e,
                exc_info=True,
            )
            self._version_strategy = None

    def _setup_mail(self):
        """
        Initialize AquilaMail subsystem from workspace config.

        Reads ``Integration.mail()`` configuration, creates :class:`MailService`,
        registers it in DI containers (with MailConfig and MailProviderRegistry),
        and sets the module-level singleton so ``send_mail``/``asend_mail`` just work.

        Uses the mail DI providers module for proper wiring:
        - MailConfig is validated through Serializers and registered in DI
        - MailService is registered in DI via ValueProvider
        - MailProviderRegistry auto-discovers IMailProvider implementations
          using Aquilia's PackageScanner (discovery system)

        The actual provider connections happen during :meth:`startup` (async).
        """
        mail_config = self.config.get_mail_config()
        if not mail_config.get("enabled", False):
            self._mail_service = None
            return

        # Register in every DI container via the DI providers module
        svc = None
        for container in self.runtime.di_containers.values():
            svc = register_mail_providers(
                container=container,
                config_data=mail_config,
                discover_providers=True,
            )

        # If no containers existed, still create the service
        if svc is None:
            config_obj = MailConfig.from_dict(mail_config)
            svc = MailService(config=config_obj)

        # Install module-level singleton for convenience API
        set_mail_service(svc)
        self._mail_service = svc

    def _setup_cache(self):
        """
        Initialize cache subsystem from workspace config.

        Reads ``Integration.cache()`` configuration, creates the appropriate
        :class:`CacheBackend` and wraps it in a :class:`CacheService`, then
        registers both in every DI container so controllers / services can
        inject ``CacheService`` or ``CacheBackend``.

        If cache middleware is enabled the ``CacheMiddleware`` layer is pushed
        onto the middleware stack (priority 26, right after templates).

        Actual backend connections (e.g. Redis ``ping``) happen lazily or
        during :meth:`startup` where ``CacheService.initialize()`` is called.
        """
        cache_config = self.config.get_cache_config()
        if not cache_config.get("enabled", False):
            self._cache_service = None
            return

        try:
            from aquilia.cache.di_providers import build_cache_config, create_cache_service, register_cache_providers

            config_obj = build_cache_config(cache_config)
            svc = create_cache_service(config_obj)

            # Register in every DI container
            for container in self.runtime.di_containers.values():
                register_cache_providers(container, svc)

            self._cache_service = svc

            # Decorator-based @cached/@invalidate resolve through this singleton.
            from aquilia.cache.decorators import set_default_cache_service

            set_default_cache_service(svc)

            # Optionally add HTTP response-cache middleware
            mw_cfg = cache_config.get("middleware", {})
            if mw_cfg.get("enabled", config_obj.middleware_enabled):
                from aquilia.cache.middleware import CacheMiddleware

                self.middleware_stack.add(
                    CacheMiddleware(
                        cache_service=svc,
                        default_ttl=mw_cfg.get("ttl", config_obj.middleware_default_ttl),
                        cacheable_methods=tuple(
                            mw_cfg.get("cacheable_methods", config_obj.middleware_cacheable_methods)
                        ),
                        vary_headers=tuple(mw_cfg.get("vary_headers", config_obj.middleware_vary_headers)),
                        namespace=mw_cfg.get("namespace", "http_response"),
                        stale_while_revalidate=mw_cfg.get(
                            "stale_while_revalidate",
                            config_obj.middleware_stale_while_revalidate,
                        ),
                        cache_authenticated=mw_cfg.get("cache_authenticated", False),
                    ),
                    scope="global",
                    priority=Priority.CACHE,
                    name="cache",
                )

        except Exception as e:
            self._cache_service = None
            self.logger.error(f"Cache subsystem init failed (non-fatal): {e}", exc_info=True)

    def _setup_storage(self):
        """
        Initialize storage subsystem from workspace config.

        Reads ``Integration.storage()`` configuration, creates the
        :class:`StorageRegistry` with all configured backends, then
        registers it in every DI container so controllers / services can
        inject ``StorageRegistry``.

        Actual backend initialization (creating dirs, connecting to S3, etc.)
        happens during :meth:`startup` where ``StorageRegistry.initialize_all()``
        is called, followed by per-backend health registration via
        :meth:`_register_storage_health`.

        Note:
            Backend classes are resolved from configuration, and a dotted path
            is imported verbatim.  Storage configuration is therefore trusted
            deployment input and must never be derived from request data.
        """
        storage_config = self.config.get_storage_config()
        if not storage_config.get("enabled", False):
            self._storage_registry = None
            return

        try:
            from aquilia.di.providers import ValueProvider
            from aquilia.storage.registry import StorageRegistry

            backend_configs = storage_config.get("backends", [])
            if not backend_configs:
                self._storage_registry = None
                return

            # Build registry from backend configs
            registry = StorageRegistry.from_config(backend_configs)

            # Register StorageRegistry in every DI container
            for container in self.runtime.di_containers.values():
                container.register(
                    ValueProvider(
                        value=registry,
                        token=StorageRegistry,
                        scope="app",
                    )
                )

            self._storage_registry = registry
            # Also store on runtime for admin fallback resolution
            self.runtime._storage_registry = registry

        except Exception as e:
            self._storage_registry = None
            self.logger.error(f"Storage subsystem init failed (non-fatal): {e}", exc_info=True)

    async def _register_storage_health(self, registry) -> None:
        """
        Probe every storage backend and publish its health.

        Registers one aggregate ``storage`` entry plus a ``storage.<alias>``
        entry per backend, so an outage on a single disk is visible instead of
        being hidden behind a blanket HEALTHY status.

        Args:
            registry: The live :class:`StorageRegistry`.

        Returns:
            ``None``.

        Note:
            Probing is best-effort: a backend that raises during ``ping`` is
            reported UNHEALTHY rather than aborting startup, since storage is
            configured as a non-required subsystem.
        """
        try:
            health_map = await registry.health_check()
        except Exception as e:
            self.health_registry.register(
                "storage",
                HealthStatus(
                    name="storage",
                    status=SubsystemStatus.UNHEALTHY,
                    message=f"Health probe failed: {e}",
                ),
            )
            return

        for alias, healthy in health_map.items():
            self.health_registry.register(
                f"storage.{alias}",
                HealthStatus(
                    name=f"storage.{alias}",
                    status=SubsystemStatus.HEALTHY if healthy else SubsystemStatus.UNHEALTHY,
                    message=f"Backend '{alias}' {'healthy' if healthy else 'unhealthy'}",
                ),
            )

        unhealthy = [alias for alias, ok in health_map.items() if not ok]
        if not health_map:
            status, message = SubsystemStatus.HEALTHY, "no backends configured"
        elif not unhealthy:
            status, message = SubsystemStatus.HEALTHY, f"{len(health_map)} backends active"
        elif len(unhealthy) < len(health_map):
            status, message = SubsystemStatus.DEGRADED, f"unhealthy: {', '.join(unhealthy)}"
        else:
            status, message = SubsystemStatus.UNHEALTHY, "all backends unhealthy"

        self.health_registry.register(
            "storage",
            HealthStatus(name="storage", status=status, message=message),
        )

    async def _setup_vectordb(self) -> None:
        """
        Open the configured vector stores by driving :class:`VectorDBSubsystem`.

        Unlike storage, this runs entirely during :meth:`startup`: opening a
        store rebuilds its index off-thread, so there is no useful synchronous
        half to split out. The subsystem itself configures ``VectorRegistry``,
        opens each store, registers ``VectorRegistry`` in DI, and publishes
        per-store health into ``ctx.health`` -- which is this server's own
        :attr:`health_registry`, so ``vectordb`` and ``vectordb.<alias>`` land
        beside the other subsystem entries.

        Failure is fatal when stores are declared. A workspace that names a
        vector store and boots without it would serve empty search results,
        which is worse than not starting. ``BaseSubsystem.initialize`` reports
        failure as an UNHEALTHY status rather than raising, so the status is
        inspected here and re-raised -- the subsystem raises ``_required`` to
        ``True`` once it finds stores to open, and that flag is only final
        *after* ``initialize`` returns.

        No-ops when ``vectordb`` is absent or disabled, so ``elips`` -- an
        optional extra -- is never imported by a workspace that does not use it.

        Raises:
            VectorStoreFault: When a declared store could not be opened.
        """
        vector_config = self.config.get_vectordb_config()
        if not vector_config.get("enabled", False):
            self._vectordb = None
            return

        from aquilia.subsystems.base import BootContext
        from aquilia.vectordb.faults import VectorStoreFault
        from aquilia.vectordb.subsystem import VectorDBSubsystem

        ctx = BootContext(
            config={"vectordb": vector_config},
            manifests=[app_ctx.manifest for app_ctx in self.runtime.meta.app_contexts],
            registry=self.runtime,
            middleware_stack=getattr(self, "middleware_stack", None),
            health=self.health_registry,
            shared_state={"effect_registry": getattr(self, "_effect_registry", None)},
        )

        subsystem = VectorDBSubsystem()
        status = await subsystem.initialize(ctx)
        self._vectordb = subsystem
        self.runtime._vector_registry = ctx.shared_state.get("vector_registry")

        if status.status is SubsystemStatus.UNHEALTHY and subsystem.required:
            raise VectorStoreFault(
                store=", ".join(s.get("alias", "?") for s in vector_config.get("stores") or []) or "vectordb",
                operation="startup",
                reason=(
                    f"vector store startup failed: {status.message}. Stores are declared, so "
                    f"booting without them would answer every search with an empty result."
                ),
            )

        self.health_registry.register(self._vectordb.name, status)

    def _setup_filesystem(self):
        """
        Initialize the filesystem subsystem from workspace config.

        Reads ``Integration.filesystem()`` configuration, builds a
        :class:`FileSystem` facade over a dedicated thread pool, and registers
        it in every DI container so controllers and services can inject
        ``FileSystem`` instead of hand-registering one.

        The pool is started during :meth:`startup` and drained during
        :meth:`shutdown`.

        Returns:
            ``None``.

        Note:
            ``sandbox_root`` should be set for any application that touches
            user-supplied paths.  Setting ``allow_unsandboxed: false`` without
            a ``sandbox_root`` is rejected at construction, so the insecure
            combination cannot be shipped silently.
        """
        fs_config = self.config.get_filesystem_config()
        if not fs_config.get("enabled", False):
            self._filesystem = None
            return

        try:
            from aquilia.di.providers import ValueProvider
            from aquilia.filesystem import FileSystem, FileSystemConfig

            filesystem = FileSystem(FileSystemConfig.from_dict(fs_config))

            for container in self.runtime.di_containers.values():
                container.register(
                    ValueProvider(
                        value=filesystem,
                        token=FileSystem,
                        scope="app",
                    )
                )

            self._filesystem = filesystem

        except Exception as e:
            self._filesystem = None
            self.logger.error(f"Filesystem subsystem init failed (non-fatal): {e}", exc_info=True)

    def _setup_i18n(self):
        """
        Initialize the i18n subsystem from workspace config.

        Reads ``Integration.i18n()`` configuration, creates an
        :class:`I18nService`, registers it in every DI container,
        adds :class:`I18nMiddleware` to the middleware stack, and
        wires template globals if a template engine is available.
        """
        i18n_config = self.config.get_i18n_config()
        if not i18n_config.get("enabled", False):
            self._i18n_service = None
            return

        try:
            from aquilia.i18n.di_integration import register_i18n_providers
            from aquilia.i18n.middleware import I18nMiddleware, build_resolver
            from aquilia.i18n.service import I18nConfig, create_i18n_service

            config_obj = I18nConfig.from_dict(i18n_config)
            svc = create_i18n_service(config_obj)
            self._i18n_service = svc

            # Register in every DI container
            for container in self.runtime.di_containers.values():
                register_i18n_providers(container, svc, config_obj)

            # Build locale resolver chain
            resolver = build_resolver(config_obj)

            # Add I18n middleware
            self.middleware_stack.add(
                I18nMiddleware(svc, resolver),
                scope="global",
                priority=Priority.I18N,  # After auth/session (15), before templates (25)
                name="i18n",
            )

            # Wire template globals if template engine exists
            if hasattr(self, "template_engine") and self.template_engine is not None:
                try:
                    from aquilia.i18n.template_integration import register_i18n_template_globals

                    register_i18n_template_globals(self.template_engine.env, svc)
                except Exception:
                    pass

        except Exception as e:
            self._i18n_service = None
            self.logger.error(f"I18n subsystem init failed (non-fatal): {e}", exc_info=True)

    def _create_task_backend(
        self,
        backend_type: str,
        tasks_config: dict,
        *,
        dead_letter_max: int,
        lease_seconds: float,
        worker_id: str | None,
    ):
        """
        Build the configured task backend.

        Args:
            backend_type: ``"memory"``, ``"redis"``, or ``"sql"``.
            tasks_config: Resolved ``Integration.tasks()`` config.
            dead_letter_max: Dead-letter retention.
            lease_seconds: Claim lifetime for distributed backends.
            worker_id: Explicit worker identity, or ``None`` to auto-derive.

        Returns:
            A :class:`~aquilia.tasks.engine.TaskBackend`, or ``None`` to let
            the caller fall back to :class:`MemoryBackend`.

        Notes:
            A distributed backend that fails to construct falls back to
            in-memory with a loud warning rather than aborting startup: the
            application can still serve requests, and the warning names the
            durability that was lost.  An unknown backend name is likewise a
            warning, not a crash, so a typo does not take production down.
        """

        if backend_type == "memory":
            return MemoryBackend(dead_letter_max=dead_letter_max)

        if backend_type == "redis":
            try:
                from aquilia.tasks.backends import RedisBackend

                return RedisBackend(
                    url=tasks_config.get("redis_url"),
                    prefix=tasks_config.get("redis_prefix", "aquilia:tasks:"),
                    lease_seconds=lease_seconds,
                    worker_id=worker_id,
                    dead_letter_max=dead_letter_max,
                )
            except Exception as e:
                self.logger.error(
                    "Redis task backend unavailable (%s); falling back to in-memory. "
                    "Queued jobs will NOT survive a restart and workers will NOT share a queue.",
                    e,
                )
                return None

        if backend_type in ("sql", "database", "db"):
            try:
                from aquilia.tasks.backends import SQLBackend

                return SQLBackend(
                    table=tasks_config.get("sql_table", "aquilia_tasks"),
                    lease_seconds=lease_seconds,
                    worker_id=worker_id,
                    dead_letter_max=dead_letter_max,
                )
            except Exception as e:
                self.logger.error(
                    "SQL task backend unavailable (%s); falling back to in-memory. "
                    "Queued jobs will NOT survive a restart.",
                    e,
                )
                return None

        self.logger.warning(
            "Unknown task backend %r; using the in-memory backend. Valid values: 'memory', 'redis', 'sql'.",
            backend_type,
        )
        return None

    def _setup_tasks(self):
        """
        Initialize the background task subsystem from workspace config.

        Reads ``Integration.tasks()`` configuration, creates a
        :class:`TaskManager`, registers it in every DI container,
        and wires event hooks for FaultEngine and admin integration.

        The actual manager ``start()`` happens during :meth:`startup`
        (async), not here. This method only creates and wires the objects.
        """
        tasks_config = self.config.get_tasks_config()
        if not tasks_config.get("enabled", False):
            self._task_manager = None
            return

        try:
            from aquilia.di.providers import ValueProvider
            from aquilia.tasks import MemoryBackend, TaskManager

            backend_type = str(tasks_config.get("backend", "memory")).lower()
            dead_letter_max = tasks_config.get("dead_letter_max", 1000)
            lease_seconds = tasks_config.get("lease_seconds", 300.0)
            worker_id = tasks_config.get("worker_id")

            backend = self._create_task_backend(
                backend_type,
                tasks_config,
                dead_letter_max=dead_letter_max,
                lease_seconds=lease_seconds,
                worker_id=worker_id,
            )
            if backend is None:
                backend = MemoryBackend(dead_letter_max=dead_letter_max)

            # Create TaskManager
            manager = TaskManager(
                backend=backend,
                num_workers=tasks_config.get("num_workers", 4),
                default_queue=tasks_config.get("default_queue", "default"),
                cleanup_interval=tasks_config.get("cleanup_interval", 300.0),
                cleanup_max_age=tasks_config.get("cleanup_max_age", 3600.0),
                scheduler_tick=tasks_config.get("scheduler_tick", 15.0),
                default_timeout=tasks_config.get("default_timeout", 300.0),
                default_max_retries=tasks_config.get("max_retries", 3),
                default_retry_delay=tasks_config.get("retry_delay", 1.0),
                default_retry_backoff=tasks_config.get("retry_backoff", 2.0),
                default_retry_max_delay=tasks_config.get("retry_max_delay", 300.0),
                lease_seconds=lease_seconds,
                heartbeat_interval=tasks_config.get("heartbeat_interval", 30.0),
                reclaim_interval=tasks_config.get("reclaim_interval", 60.0),
                dedup_ttl=tasks_config.get("dedup_ttl", 3600.0),
            )

            # auto_start=False leaves workers stopped so the app can drive the
            # manager explicitly (batch runners, tests, one-off CLI processes).
            self._task_auto_start = bool(tasks_config.get("auto_start", True))

            self._task_manager = manager

            # Give the mail subsystem a scheduler for delivery retries. Mail
            # deliberately has no scheduler of its own; without this binding,
            # transient send failures surface to the caller instead of being
            # retried with backoff.
            if getattr(self, "_mail_service", None) is not None:
                self._mail_service.bind_task_manager(manager)

            # Register TaskManager in every DI container
            for container in self.runtime.di_containers.values():
                container.register(
                    ValueProvider(
                        value=manager,
                        token=TaskManager,
                        scope="app",
                    )
                )

            # Wire dead-letter hook to FaultEngine for observability
            if hasattr(self, "fault_engine") and self.fault_engine:
                _fault_engine_ref = self.fault_engine  # capture for closure

                def _task_dead_letter_fault(job):
                    """Log a fault when a task exhausts retries.

                    FaultEngine.process() is async so we schedule it on the
                    running loop rather than calling a nonexistent sync method.
                    """
                    import asyncio

                    fault = Fault(
                        code="TASK_DEAD_LETTER",
                        message=(f"Task {job.name or job.func_ref} permanently failed after {job.retry_count} retries"),
                        domain=FaultDomain.custom("TASKS", "Background task faults"),
                    )

                    try:
                        loop = asyncio.get_running_loop()
                        loop.create_task(_fault_engine_ref.process(fault, app="tasks"))
                    except RuntimeError:
                        # No running loop — just log
                        self.logger.error("[TASK_DEAD_LETTER] %s", fault.message)

                manager.on_dead_letter(_task_dead_letter_fault)

            # Wire the QueueEffect to use TaskManager via TaskQueueProvider
            try:
                from aquilia.effects import TaskQueueProvider

                self._task_queue_provider = TaskQueueProvider(task_manager=manager)
            except ImportError:
                self._task_queue_provider = None

            # Discover and register @task-decorated functions from all modules
            # This ensures tasks defined in module tasks.py are importable and
            # their descriptors are available for the TaskManager.
            try:
                from aquilia.tasks.decorators import get_registered_tasks

                get_registered_tasks()
            except Exception:
                pass

        except Exception as e:
            self._task_manager = None
            self.logger.error(f"Tasks subsystem init failed (non-fatal): {e}", exc_info=True)

    def _setup_error_tracker(self):
        """
        Initialize the error tracker and wire it to the FaultEngine.

        The ErrorTracker listens on every fault emitted by the FaultEngine
        and records it for the admin error monitoring page.
        """
        try:
            from aquilia.admin.error_tracker import get_error_tracker

            tracker = get_error_tracker()
            self._error_tracker = tracker

            # Wire to FaultEngine listener — tracker.capture IS the callback
            if hasattr(self, "fault_engine") and self.fault_engine:
                self.fault_engine.on_fault(tracker.capture)

        except Exception:
            self._error_tracker = None

    def _resolve_store_from_name(self, store_name: str, **kwargs):
        """
        Resolve a PersistencePolicy.store_name string to an actual SessionStore instance.

        This is the canonical mapping from store name labels to concrete store objects.
        Handles all known store types and provides a safe fallback to MemoryStore.

        Args:
            store_name: The store name label (e.g., "memory", "default", "file", "redis")
            **kwargs: Additional store-specific configuration (unknown keys are ignored)

        Returns:
            A concrete SessionStore instance
        """

        store_name = (store_name or "memory").lower().strip()

        # "default" is an alias for "memory"
        if store_name in ("memory", "default", "mem", "in-memory"):
            max_sessions = kwargs.get("max_sessions", 10000)
            if not isinstance(max_sessions, int):
                max_sessions = 10000
            return MemoryStore(max_sessions=max_sessions)
        elif store_name in ("file", "filesystem", "fs"):
            directory = kwargs.get("directory", "/tmp/aquilia_sessions")
            if not directory:
                directory = "/tmp/aquilia_sessions"
            return FileStore(directory=directory)
        elif store_name == "redis":
            # The sessions docs always claimed this type; it used to silently
            # fall back to MemoryStore. Requires ``pip install redis``.
            redis_url = kwargs.get("redis_url") or kwargs.get("url") or "redis://localhost:6379/0"
            try:
                import redis.asyncio as aioredis
            except ImportError:
                self.logger.warning(
                    "Session store 'redis' requires the 'redis' package (pip install redis); "
                    "falling back to MemoryStore."
                )
                return MemoryStore()
            from aquilia.sessions.store import RedisStore

            return RedisStore(
                aioredis.from_url(redis_url),
                key_prefix=kwargs.get("key_prefix", "aquilia:session:"),
            )
        else:
            self.logger.warning(
                f"Unknown session store name '{store_name}', falling back to MemoryStore. "
                f"Valid store names: 'memory', 'default', 'file', 'redis'"
            )
            return MemoryStore(
                max_sessions=kwargs.get("max_sessions", 10000) if isinstance(kwargs.get("max_sessions"), int) else 10000
            )

    def _resolve_transport_from_policy(self, transport_policy):
        """
        Resolve a TransportPolicy to an actual SessionTransport instance.

        This is the canonical mapping from TransportPolicy.adapter strings to concrete
        transport objects.

        Args:
            transport_policy: A TransportPolicy instance with adapter, cookie_*, header_* settings

        Returns:
            A concrete SessionTransport instance
        """

        adapter = getattr(transport_policy, "adapter", "cookie")

        if adapter in ("cookie", "cookies"):
            return CookieTransport(transport_policy)
        elif adapter in ("header", "headers"):
            return HeaderTransport(transport_policy)
        elif adapter == "token":
            # Token-based typically uses header transport with the token header
            return HeaderTransport(transport_policy)
        else:
            self.logger.warning(
                f"Unknown transport adapter '{adapter}', falling back to CookieTransport. "
                f"Valid adapters: 'cookie', 'header', 'token'"
            )
            return CookieTransport(transport_policy)

    def _should_disable_secure_cookies(self) -> bool:
        """
        Detect whether ``cookie_secure`` should be forced to ``False``.

        When running in dev mode on plain HTTP (e.g. ``http://localhost:8000``),
        browsers silently refuse to send cookies marked ``Secure``.  This causes
        session-based features (admin login, auth) to loop endlessly.

        We disable ``Secure`` when ANY of these conditions is true:

        * ``self._is_debug()`` returns True (dev mode)
        * ``AQUILIA_ENV`` is ``"dev"`` or ``"development"``
        * The server config has ``mode: dev`` or ``server.mode: dev``
        * The configured host is ``127.0.0.1`` or ``localhost``
        """
        import os

        if self._is_debug():
            return True

        env = os.environ.get("AQUILIA_ENV", "").lower()
        if env in ("dev", "development", "test"):
            return True

        mode = self.config.get("mode", self.config.get("server.mode", ""))
        if isinstance(mode, str) and mode.lower() in ("dev", "development", "test"):
            return True

        host = self.config.get("server.host", self.config.get("host", ""))
        return bool(isinstance(host, str) and host in ("127.0.0.1", "localhost", "0.0.0.0"))

    def _apply_dev_cookie_override(self, transport) -> None:
        """
        If running in dev mode, force ``cookie_secure=False`` on the
        transport's underlying policy so browsers accept cookies over
        plain HTTP.
        """
        if not self._should_disable_secure_cookies():
            return

        policy = getattr(transport, "policy", None)
        if policy is None:
            return

        if getattr(policy, "cookie_secure", False):
            try:
                object.__setattr__(policy, "cookie_secure", False)
            except (AttributeError, TypeError, Exception):
                pass  # frozen dataclass -- can't patch

    def _create_session_engine(self, session_config: dict):
        """
        Create SessionEngine from configuration.

        Handles three configuration formats:

        1. Integration.sessions() format -- "policy" (singular) key with direct objects:
           {"enabled": True, "policy": <SessionPolicy>, "store": <MemoryStore>, "transport": <CookieTransport>}

        2. Workspace.sessions(policies=[...]) format -- "policies" (plural) key with a list:
           {"enabled": True, "policies": [<SessionPolicy>, <SessionPolicy>, ...]}

        3. Traditional dict format -- raw dictionaries for each sub-config:
           {"enabled": True, "policy": {"name": "...", "ttl_days": 7, ...}, "store": {"type": "memory"}, ...}

        Args:
            session_config: Session configuration dictionary

        Returns:
            Configured SessionEngine
        """
        from datetime import timedelta

        # New-6 scoping/laziness keys apply to every policy format:
        # ``path_prefix`` restricts the session lifecycle to one URL prefix
        # (no cookies on out-of-scope API routes), ``persist_anonymous``
        # stops untouched anonymous sessions from reaching the store.
        def _apply_scope_keys(policy):
            scope_cfg = session_config.get("scope", {})
            if isinstance(scope_cfg, dict):
                if "path_prefix" in scope_cfg:
                    object.__setattr__(policy, "path_prefix", scope_cfg["path_prefix"])
                if "persist_anonymous" in scope_cfg:
                    object.__setattr__(policy, "persist_anonymous", scope_cfg["persist_anonymous"])
            return policy

        # ── Format 1: Integration.sessions() -- direct policy object (singular) ──
        if "policy" in session_config and not isinstance(session_config["policy"], dict):
            from aquilia.sessions.policy import SessionPolicyBuilder

            policy = session_config["policy"]
            if isinstance(policy, SessionPolicyBuilder):
                policy = policy.build()
            store = session_config.get("store")
            transport_config = session_config.get("transport")

            # Resolve store: object → keep, dict → build, str → resolve, None → resolve from policy
            if store is None:
                store = self._resolve_store_from_name(policy.persistence.store_name if policy.persistence else "memory")
            elif isinstance(store, str):
                # String store name from config (e.g., "memory") -- resolve to object
                store = self._resolve_store_from_name(store)
            elif isinstance(store, dict):
                store = self._resolve_store_from_name(
                    store.get("type", "memory"), **{k: v for k, v in store.items() if k != "type" and v is not None}
                )
            # else: store is already a concrete SessionStore object -- use as-is

            # Resolve transport: object → keep, dict → build, None → resolve from policy.
            # When policy is a full SessionPolicy object (from Workspace), always prefer
            # policy.transport to avoid the merged default_session_config dict (which has
            # cookie_secure=True) overriding the workspace's explicit cookie_secure=False.
            if transport_config is None or (
                isinstance(transport_config, dict) and hasattr(policy, "transport") and policy.transport is not None
            ):
                transport = self._resolve_transport_from_policy(policy.transport)
            elif isinstance(transport_config, dict):
                tp = TransportPolicy(**transport_config)
                transport = self._resolve_transport_from_policy(tp)
            else:
                transport = transport_config

            self._apply_dev_cookie_override(transport)

            return SessionEngine(policy=_apply_scope_keys(policy), store=store, transport=transport)

        # ── Format 2: Workspace.sessions(policies=[...]) -- policy list (plural) ──
        if "policies" in session_config:
            policies_list = session_config["policies"]

            if not policies_list:
                self.logger.warning("Workspace sessions config has empty policies list, creating default SessionPolicy")
                policies_list = [SessionPolicy(name="default")]

            # Use the first policy as the primary engine policy.
            # In production multi-policy setups, a PolicyRouter would select
            # the appropriate policy per-request; for now we use the first one
            # (typically the "web" policy) as default.
            from aquilia.sessions.policy import SessionPolicyBuilder

            policy = policies_list[0]
            if isinstance(policy, SessionPolicyBuilder):
                policy = policy.build()

            # Resolve store from PersistencePolicy.store_name
            # The store_name is a label string (e.g., "memory", "default", "redis"),
            # NOT a store object -- we must resolve it to a concrete SessionStore.
            store_name = "memory"
            if policy.persistence and hasattr(policy.persistence, "store_name"):
                store_name = policy.persistence.store_name

            # Allow extra store kwargs from session_config
            store_kwargs = {}
            if isinstance(session_config.get("store"), dict):
                store_kwargs = {k: v for k, v in session_config["store"].items() if k != "type"}

            store = self._resolve_store_from_name(store_name, **store_kwargs)

            # Resolve transport from TransportPolicy object on the policy
            transport = self._resolve_transport_from_policy(policy.transport)

            # Dev mode: disable cookie_secure so sessions work on http://localhost
            self._apply_dev_cookie_override(transport)

            engine = SessionEngine(policy=_apply_scope_keys(policy), store=store, transport=transport)

            return engine

        # ── Format 3: Traditional dict format -- build everything from dicts ──
        policy_config = session_config.get("policy", {})
        if isinstance(policy_config, dict):
            policy = SessionPolicy(
                name=policy_config.get("name", "user_default"),
                ttl=timedelta(days=policy_config.get("ttl_days", 7)),
                idle_timeout=timedelta(minutes=policy_config.get("idle_timeout_minutes", 30)),
                rotate_on_use=False,
                rotate_on_privilege_change=policy_config.get("rotate_on_privilege_change", True),
                persistence=PersistencePolicy(
                    enabled=True,
                    store_name=policy_config.get("store_name", "default"),
                    write_through=True,
                ),
                concurrency=ConcurrencyPolicy(
                    max_sessions_per_principal=policy_config.get("max_sessions_per_principal", 5),
                    behavior_on_limit="evict_oldest",
                ),
                transport=TransportPolicy(
                    adapter=session_config.get("transport", {}).get("adapter", "cookie"),
                    cookie_name=session_config.get("transport", {}).get("cookie_name", "aquilia_session"),
                    cookie_httponly=session_config.get("transport", {}).get("cookie_httponly", True),
                    cookie_secure=session_config.get("transport", {}).get("cookie_secure", True),
                    cookie_samesite=session_config.get("transport", {}).get("cookie_samesite", "lax"),
                    header_name=session_config.get("transport", {}).get("header_name", "X-Session-ID"),
                ),
                scope="user",
            )
        else:
            # Unexpected: policy is neither a dict nor a SessionPolicy object
            # This shouldn't happen, but handle defensively
            self.logger.warning(f"Unexpected policy config type: {type(policy_config)}, using defaults")
            policy = SessionPolicy(name="user_default")

        # Resolve store using the canonical resolver
        store_config = session_config.get("store", {})
        if isinstance(store_config, dict):
            store_type = store_config.get("type", "memory")
            store_kwargs = {k: v for k, v in store_config.items() if k != "type"}
            store = self._resolve_store_from_name(store_type, **store_kwargs)
        else:
            store = self._resolve_store_from_name("memory")

        # Resolve transport using the canonical resolver
        transport = self._resolve_transport_from_policy(policy.transport)

        # Dev mode: disable cookie_secure so sessions work on http://localhost
        self._apply_dev_cookie_override(transport)

        # Create engine
        engine = SessionEngine(
            policy=_apply_scope_keys(policy),
            store=store,
            transport=transport,
        )

        return engine

    def _bootstrap_signing(self) -> None:
        """
        Initialise the :mod:`aquilia.signing` engine from config.

        Resolution order for the signing secret
        (:func:`aquilia.auth.config.resolve_signing_secret` — shared with the
        auth token engine, tested, and default-free):

        1. ``AquilaConfig.Signing.secret``  (signing owns signing)
        2. ``AquilaConfig.Auth.secret_key`` (user-set; injected defaults are
           treated as unset — a default can never outrank operator config)
        3. Environment variable ``AQ_SECRET_KEY``
        4. Environment variable ``SECRET_KEY``
        5. Insecure dev fallback ``"aquilia-dev-secret-key-CHANGEME"``
           (warned in non-DEV modes)

        Any configured ``fallback_secrets`` are also wired in for transparent
        key rotation.
        """
        from aquilia.auth.config import AuthSettings, resolve_signing_secret

        # 1. New signing config section
        signing_cfg = self.config.get("signing", {}) or {}
        signing_secret = signing_cfg.get("secret") if isinstance(signing_cfg, dict) else None

        # 2. Auth secret (user-set only — the loader no longer injects one)
        auth_settings = AuthSettings.from_config(self.config.get_auth_config() or {})

        secret, source = resolve_signing_secret(
            signing_secret=signing_secret,
            auth_settings=auth_settings,
        )

        _INSECURE_FALLBACK = "aquilia-dev-secret-key-CHANGEME"

        if not secret:
            self.logger.warning(
                "aquilia.signing: no secret_key configured — using insecure "
                "dev fallback.  Set AQ_SECRET_KEY or AquilaConfig.Signing.secret "
                "before going to production."
            )
            secret = _INSECURE_FALLBACK
        else:
            self.logger.debug("aquilia.signing: secret resolved from %s", source)

        # Gather fallback secrets (for key rotation)
        fallback_secrets: list[str] = []
        if isinstance(signing_cfg, dict):
            raw_fb = signing_cfg.get("fallback_secrets", [])
            if isinstance(raw_fb, (list, tuple)):
                fallback_secrets = [s for s in raw_fb if s]

        algorithm = "HS256"
        if isinstance(signing_cfg, dict):
            algorithm = signing_cfg.get("algorithm", "HS256") or "HS256"
        salt = "aquilia.signing"
        if isinstance(signing_cfg, dict):
            salt = signing_cfg.get("salt", "aquilia.signing") or "aquilia.signing"

        try:
            if secret == _INSECURE_FALLBACK:
                # Skip the length warning for the known dev fallback: it is
                # short by construction, so "signing secret is only N bytes"
                # measured against it is unexplained noise -- the fallback
                # notice above already says what to do.
                _signing.configure(
                    secret=secret,
                    fallback_secrets=fallback_secrets or None,
                    algorithm=algorithm,
                    salt=salt,
                    _skip_length_check=True,
                )
            else:
                _signing.configure(
                    secret=secret,
                    fallback_secrets=fallback_secrets or None,
                    algorithm=algorithm,
                    salt=salt,
                )
        except Exception as exc:
            self.logger.warning(
                "aquilia.signing: configuration failed (%s) — signing will be "
                "unavailable until configure() is called manually.",
                exc,
            )

    def _build_guard_pipeline(self, auth_settings: Any, auth_initialized: bool) -> Any:
        """
        Build the route-level guard pipeline.

        Composition:

        * ``Auth.global_guards`` — the NestJS ``APP_GUARD`` equivalent;
        * an implicit ``AuthGuard`` when ``require_auth_by_default`` is on
          but the auth middleware did not mount — protect-by-default must
          survive "configure keys without HTTP middleware" deployments, with
          ``@Public()`` as the per-route exemption.

        The pipeline is passed to the ControllerEngine and executes for
        every controller route (global → module → route guards). A guard
        reference that cannot be resolved fails the boot in every mode —
        a typo'd global guard must never silently disable protection.
        """
        from aquilia.auth.guards import AuthGuard, GuardPipeline

        guards: list[Any] = []

        for entry in auth_settings.global_guards:
            guards.append(self._resolve_guard_reference(entry))

        if auth_settings.require_auth_by_default and not auth_initialized:
            if auth_settings.enabled:
                self.logger.warning(
                    "auth.require_auth_by_default is set but the auth middleware failed to "
                    "initialize; an implicit AuthGuard still enforces it at the route level."
                )
            else:
                self.logger.info(
                    "auth.require_auth_by_default is active without the framework auth "
                    "pipeline: an implicit AuthGuard enforces it per-route (@Public() "
                    "routes are exempt). Apps managing their own tokens should register "
                    "their verifier via auth.global_guards instead."
                )
            guards.append(AuthGuard())

        return GuardPipeline(guards)

    def _resolve_guard_reference(self, entry: Any) -> Any:
        """
        Resolve a guard reference (``module.Class``, ``module:Class``,
        ComponentRef, class, or instance).

        Raises:
            ConfigInvalidFault: The reference is a string that does not
                resolve — with the expected ``module.Class`` form spelled
                out, since bare class names are the common mistake.
        """
        if isinstance(entry, str):
            import importlib

            if ":" in entry:
                module_path, attr = entry.split(":", 1)
            elif "." in entry:
                module_path, attr = entry.rsplit(".", 1)
            else:
                raise ConfigInvalidFault(
                    key="guards",
                    reason=(
                        f"Guard reference {entry!r} must be a dotted path "
                        "('module.Class' or 'module:Class'), a class, or an instance."
                    ),
                )
            try:
                module = importlib.import_module(module_path)
                resolved = getattr(module, attr)
            except (ValueError, ImportError, AttributeError) as err:
                raise ConfigInvalidFault(
                    key="guards",
                    reason=f"Could not import guard {entry!r}: {err}",
                ) from err
            return resolved

        # ComponentRef: "module.path:ClassName"
        class_path = getattr(entry, "class_path", None)
        if class_path and ":" in class_path:
            import importlib

            module_path, attr = class_path.split(":", 1)
            try:
                module = importlib.import_module(module_path)
                return getattr(module, attr)
            except (ImportError, AttributeError) as err:
                raise ConfigInvalidFault(
                    key="guards",
                    reason=f"Could not import guard {class_path!r}: {err}",
                ) from err

        return entry

    def _create_auth_manager(self, auth_settings: Any) -> AuthManager:
        """
        Create AuthManager from the canonical :class:`AuthSettings`.

        Every configurable concern is wired here — stores (memory / database
        / redis tokens / ready-made objects), the password hasher, the rate
        limiter, the principal factory, and the token engine constructed
        from the same settings the config layer resolved (one TTL unit, one
        issuer/audience, one secret — no divergent constructor defaults).
        """
        from aquilia.auth.manager import AuthManager, RateLimiter
        from aquilia.auth.tokens import KeyDescriptor, KeyRing, TokenManager

        # ── 1. Stores ─────────────────────────────────────────────────────
        identity_store = self._resolve_identity_store(auth_settings)
        credential_store = self._resolve_credential_store(auth_settings)
        token_store = self._resolve_token_store(auth_settings)

        # ── 2. Token engine (single source: AuthSettings) ─────────────────
        from aquilia.auth.config import RETIRED_INSECURE_SECRETS

        secret = auth_settings.secret_key
        is_dev = (
            self.mode == RegistryMode.DEV
            or self.config.get("mode", "") == "dev"
            or self.config.get("server.mode", "") == "dev"
            or self._is_debug()
        )
        if secret in RETIRED_INSECURE_SECRETS and not is_dev:
            raise ConfigInvalidFault(
                key="auth.tokens.secret_key",
                reason=(
                    "Auth secret_key is insecure or unset in non-DEV mode. "
                    "Set a strong secret via AQ_SECRET_KEY, AquilaConfig.Auth.secret_key, "
                    "or AQ_AUTH__TOKENS__SECRET_KEY."
                ),
            )

        # Generate KeyRing — algorithm is read from config, default HS256
        # (stdlib, no extra deps). Asymmetric algorithms (RS256, ES256,
        # EdDSA) require ``pip install cryptography``.
        algorithm = auth_settings.algorithm
        if secret is None:
            # DEV (or tests): ephemeral per-process secret. Warned — tokens
            # do not survive restarts and cannot be verified by other
            # processes.
            self.logger.warning(
                "auth: no secret_key configured — generated an ephemeral signing secret. "
                "Tokens will not validate after restart; set Auth.secret_key for anything "
                "beyond local development."
            )
        key = KeyDescriptor.generate(
            kid="active",
            algorithm=algorithm,
            secret=secret if algorithm.startswith("HS") else None,
        )
        key_ring = KeyRing([key])

        token_manager = TokenManager(
            key_ring=key_ring,
            token_store=token_store,
            config=auth_settings.to_token_config(),
        )

        # ── 3. Password hasher (wired from config, was previously dropped) ──
        password_hasher = self._build_password_hasher(auth_settings.password_hasher)

        # ── 4. Rate limiter ───────────────────────────────────────────────
        rate_limiter = RateLimiter(
            max_attempts=auth_settings.rate_limit_max_attempts,
            window_seconds=auth_settings.rate_limit_window_seconds,
            lockout_duration=auth_settings.rate_limit_lockout_seconds,
        )

        # ── 5. Principal factory ──────────────────────────────────────────
        principal_builder = None
        if auth_settings.principal_factory:
            principal_builder = self._resolve_guard_reference(auth_settings.principal_factory)
            if not callable(principal_builder):
                raise ConfigInvalidFault(
                    key="auth.security.principal_factory",
                    reason=f"principal_factory {auth_settings.principal_factory!r} did not resolve to a callable",
                )

        manager = AuthManager(
            identity_store=identity_store,
            credential_store=credential_store,
            token_manager=token_manager,
            password_hasher=password_hasher,
            rate_limiter=rate_limiter,
            principal_builder=principal_builder,
        )

        # ── 6. Initial users (memory store bootstrap) ─────────────────────
        self._seed_initial_users(auth_settings, manager)
        return manager

    def _seed_initial_users(self, auth_settings: Any, manager: AuthManager) -> None:
        """
        Seed ``auth.initial_users`` into the identity/credential stores.

        Supported on the memory stores (the bootstrap use-case: dev/test
        users defined directly in config). Durable stores should manage
        users through their own migration/provisioning path — attempting to
        seed them logs a clear warning instead of silently no-op'ing.
        """
        initial_users = getattr(auth_settings, "initial_users", None)
        if not initial_users:
            return

        from aquilia.auth.stores import MemoryCredentialStore, MemoryIdentityStore

        if not isinstance(manager.identity_store, MemoryIdentityStore) or not isinstance(
            manager.credential_store, MemoryCredentialStore
        ):
            self.logger.warning(
                "auth.initial_users is only supported with the memory identity/credential "
                "stores; durable stores must provision users themselves (skipping %d users).",
                len(initial_users),
            )
            return

        import uuid

        hasher = manager.password_hasher
        for user_cfg in initial_users:
            try:
                user_id = user_cfg.get("id", str(uuid.uuid4()))

                attributes = dict(user_cfg.get("attributes", {}))
                if "email" in user_cfg:
                    attributes.setdefault("email", user_cfg["email"])
                if "display_name" in user_cfg or "username" in user_cfg:
                    attributes.setdefault("display_name", user_cfg.get("display_name", user_cfg.get("username", "")))
                if "roles" in user_cfg:
                    attributes.setdefault("roles", list(user_cfg["roles"]))
                if "scopes" in user_cfg:
                    attributes.setdefault("scopes", list(user_cfg["scopes"]))

                from aquilia.auth.core import Identity, IdentityStatus, IdentityType

                identity = Identity(
                    id=user_id,
                    type=IdentityType(user_cfg.get("type", "user")),
                    status=IdentityStatus(user_cfg.get("status", "active")),
                    attributes=attributes,
                    tenant_id=user_cfg.get("tenant_id"),
                )
                manager.identity_store._identities[user_id] = identity
                manager.identity_store._reindex(user_id, attributes)

                password = user_cfg.get("password")
                if password:
                    from aquilia.auth.core import PasswordCredential

                    credential = PasswordCredential(
                        identity_id=user_id,
                        password_hash=hasher.hash(password),
                    )
                    manager.credential_store._passwords[user_id] = credential
            except Exception as e:
                self.logger.warning(f"Failed to load initial user: {e}")

    def _build_password_hasher(self, hasher_cfg: Any) -> Any:
        """Build a ``PasswordHasher`` from config (dict / HasherConfig / instance)."""
        from aquilia.auth.hashing import HasherConfig, PasswordHasher

        if hasher_cfg is None:
            return PasswordHasher()
        if isinstance(hasher_cfg, PasswordHasher):
            return hasher_cfg
        if isinstance(hasher_cfg, HasherConfig):
            return PasswordHasher.from_config(hasher_cfg)
        if isinstance(hasher_cfg, dict):
            return PasswordHasher.from_config(HasherConfig.from_dict(hasher_cfg))
        if hasattr(hasher_cfg, "algorithm") and not isinstance(hasher_cfg, str):
            # HasherConfig-shaped object (e.g. legacy pyconfig builder)
            return PasswordHasher.from_config(HasherConfig.from_dict(vars(hasher_cfg)))
        return PasswordHasher()

    def _resolve_identity_store(self, auth_settings: Any) -> Any:
        """Identity store from settings: object, dict spec, or store shorthand."""
        from aquilia.auth.stores import MemoryIdentityStore
        from aquilia.auth.stores_db import DatabaseIdentityStore

        spec = auth_settings.identity_store
        if spec is None:
            spec = {"type": auth_settings.store_type or "memory"}

        if isinstance(spec, dict):
            store_type = (spec.get("type") or "memory").lower()
            if store_type in ("memory", "mem", "in-memory"):
                return MemoryIdentityStore()
            if store_type in ("database", "db", "sql"):
                return DatabaseIdentityStore(self._auth_database(spec.get("url")))
            raise ConfigInvalidFault(
                key="auth.identity_store",
                reason=(
                    f"Unknown identity store type {store_type!r}. "
                    "Available: memory, database (or pass a ready-made store object)."
                ),
            )
        return spec

    def _resolve_credential_store(self, auth_settings: Any) -> Any:
        """Credential store from settings: object, dict spec, or store shorthand."""
        from aquilia.auth.stores import MemoryCredentialStore
        from aquilia.auth.stores_db import DatabaseCredentialStore

        spec = auth_settings.credential_store
        if spec is None:
            spec = {"type": auth_settings.store_type or "memory"}

        if isinstance(spec, dict):
            store_type = (spec.get("type") or "memory").lower()
            if store_type in ("memory", "mem", "in-memory"):
                return MemoryCredentialStore()
            if store_type in ("database", "db", "sql"):
                return DatabaseCredentialStore(self._auth_database(spec.get("url")))
            raise ConfigInvalidFault(
                key="auth.credential_store",
                reason=(
                    f"Unknown credential store type {store_type!r}. "
                    "Available: memory, database (or pass a ready-made store object)."
                ),
            )
        return spec

    def _resolve_token_store(self, auth_settings: Any) -> Any:
        """Token store from settings: object or dict spec (memory/redis/database)."""
        from aquilia.auth.stores import MemoryTokenStore, RedisTokenStore
        from aquilia.auth.stores_db import DatabaseTokenStore

        spec = auth_settings.token_store
        if spec is None:
            return MemoryTokenStore()

        if isinstance(spec, dict):
            store_type = (spec.get("type") or "memory").lower()
            if store_type in ("memory", "mem", "in-memory"):
                return MemoryTokenStore()
            if store_type == "redis":
                redis_url = spec.get("url") or spec.get("redis_url") or "redis://localhost:6379/0"
                try:
                    import redis.asyncio as aioredis
                except ImportError as err:
                    raise ConfigInvalidFault(
                        key="auth.token_store",
                        reason="Redis token store requires the 'redis' package (pip install redis).",
                    ) from err
                prefix = spec.get("key_prefix", "aquilauth:")
                return RedisTokenStore(aioredis.from_url(redis_url), key_prefix=prefix)
            if store_type in ("database", "db", "sql"):
                return DatabaseTokenStore(self._auth_database(spec.get("url")))
            raise ConfigInvalidFault(
                key="auth.token_store",
                reason=f"Unknown token store type {store_type!r}. Available: memory, redis, database.",
            )
        return spec

    def _auth_database(self, url: str | None = None):
        """
        The database handle for auth stores.

        Prefers the shared application database (single connection pool);
        falls back to configuring one from *url* (or the database config)
        when the app has none. Resolution is deferred to first query — the
        app database is configured later in startup than auth wiring.
        """
        from aquilia.db.engine import AquiliaDatabase

        db_url = url
        if db_url is None:
            db_cfg = self.config.get_database_config() or {}
            db_url = db_cfg.get("url") or "sqlite:///aquilia_auth.sqlite3"

        class _SharedOrOwn:
            """Use the app's configured database when it exists; else our own lazy instance."""

            def __init__(self, fallback_url: str):
                self._fallback = AquiliaDatabase(fallback_url)
                self._own = False

            def _db(self):
                if self._own:
                    return self._fallback
                from aquilia.db.engine import get_database

                try:
                    return get_database()
                except Exception:
                    self._own = True
                    return self._fallback

            async def execute(self, sql, params=None, model=""):
                return await self._db().execute(sql, params, model=model)

            async def execute_many(self, sql, params_list, model=""):
                return await self._db().execute_many(sql, params_list, model=model)

            async def fetch_all(self, sql, params=None, model=""):
                return await self._db().fetch_all(sql, params, model=model)

            async def fetch_one(self, sql, params=None, model=""):
                return await self._db().fetch_one(sql, params, model=model)

        return _SharedOrOwn(db_url)

    async def _load_controllers(self):
        """Load and compile controllers from all apps."""
        if not self.controller_compiler:
            return

        # Keep track of all compiled controllers for validation
        compiled_controllers = []

        for app_ctx in self.runtime.meta.app_contexts:
            # Import and compile controllers
            for controller_path in app_ctx.controllers:
                try:
                    controller_class = self._import_controller_class(controller_path)

                    # Get route prefix from AppContext (workspace source of truth)
                    route_prefix = app_ctx.route_prefix

                    # Compile controller
                    module_versioning = None
                    if app_ctx.manifest and hasattr(app_ctx.manifest, "versioning"):
                        mv_raw = app_ctx.manifest.versioning
                        if mv_raw is not None:
                            if hasattr(mv_raw, "to_dict"):
                                module_versioning = mv_raw.to_dict()
                            elif isinstance(mv_raw, dict):
                                module_versioning = mv_raw

                    compiled = self.controller_compiler.compile_controller(
                        controller_class,
                        base_prefix=route_prefix,
                        version_strategy=self._version_strategy,
                        module_versioning=module_versioning,
                    )

                    # Inject app context info for DI resolution
                    manifest_guards = getattr(app_ctx.manifest, "guards", None)
                    resolved_module_guards = (
                        [self._resolve_guard_reference(g) for g in manifest_guards] if manifest_guards else []
                    )
                    for route in compiled.routes:
                        route.app_name = app_ctx.name
                        # ── Manifest guards → route-level pipeline ──
                        # AppManifest.guards applies to every route of the
                        # module's controllers; resolved once per app at load
                        # time (dotted paths / ComponentRefs / classes /
                        # instances) and stamped on each compiled route.
                        if resolved_module_guards:
                            route.module_guards = list(resolved_module_guards)

                    # ── VERSIONING: Register controller & route versions ──
                    if self._version_strategy is not None:
                        self._register_controller_versions(compiled)

                    # Register with controller router
                    self.controller_router.add_controller(compiled)
                    compiled_controllers.append(compiled)

                except Exception as e:
                    self.logger.error(
                        f"Error loading controller {controller_path} from {app_ctx.name}: {e}", exc_info=True
                    )

        # Step 1.1: Auto-load starter controller in debug mode
        starter_compiled = await self._load_starter_controller()
        if starter_compiled:
            compiled_controllers.append(starter_compiled)

        # VALIDATION: Check for conflicts in the fully assembled tree
        conflicts = self.controller_compiler.validate_route_tree(compiled_controllers)
        if conflicts:
            self.logger.critical("ROUTE CONFLICTS DETECTED:")
            for c in conflicts:
                self.logger.critical(
                    f"  {c['method']} {c['route1']['path']}: {c['route1']['controller']} vs {c['route2']['controller']}"
                )
            raise RoutingFault(
                code="ROUTE_CONFLICT",
                message=f"Found {len(conflicts)} route conflicts. Check logs for details.",
            )

        # Step 1.2: Initialize WebSocket runtime and load socket controllers
        await self.aquila_sockets.initialize()
        await self._load_socket_controllers()

        # Chains are folded per namespace, so they have to be built after the
        # namespaces exist and after @Socket-derived middleware is registered.
        self.aquila_sockets.build_chains()

        # Initialize controller router
        self.controller_router.initialize()

        # Step 1.5: Register fault handlers from manifests
        self._register_fault_handlers()

        # Step 1.6: Register template providers on all compiled app containers
        if getattr(self, "template_engine", None) is not None:
            for container in self.runtime.di_containers.values():
                register_template_providers(container, engine=self.template_engine)

        # Step 2: Register OpenAPI/Docs routes if enabled
        if self.config.get("docs_enabled", True):
            self._setup_specula()

    def _register_controller_versions(self, compiled):
        """
        Register controller and route version bindings in the version graph.

        Called during ``_load_controllers`` for each compiled controller when
        the versioning subsystem is active.  Reads the controller-level
        ``version`` attribute and per-route ``__version_metadata__`` set by
        the ``@version()`` / ``@version_range()`` decorators.

        This populates the compile-time :class:`VersionGraph` so the
        :class:`VersionNegotiator` and :class:`SunsetEnforcer` can operate
        in O(1) at request time.
        """

        strategy = self._version_strategy
        controller_class = compiled.controller_class

        # ── Controller-level version ─────────────────────────────────────
        ctrl_version_raw = getattr(controller_class, "version", None)
        ctrl_is_neutral = ctrl_version_raw is VERSION_NEUTRAL

        if ctrl_version_raw and not ctrl_is_neutral:
            try:
                ctrl_version = strategy.parser.parse(str(ctrl_version_raw))
                strategy.register_version(ctrl_version)
                strategy.register_controller_version(
                    ctrl_version,
                    controller_class.__name__,
                )
            except Exception as e:
                self.logger.warning(
                    "Could not parse version '%s' on %s: %s",
                    ctrl_version_raw,
                    controller_class.__name__,
                    e,
                )

        # ── Route-level versions ─────────────────────────────────────────
        for route in compiled.routes:
            handler_name = route.route_metadata.handler_name
            handler_func = getattr(controller_class, handler_name, None)
            if handler_func is None:
                continue

            # Check for @version() / @version_neutral / @version_range()
            version_meta = getattr(handler_func, "__version_metadata__", None)
            if version_meta:
                # Store on CompiledRoute for engine dispatch
                route.version_metadata = version_meta

                if version_meta.get("neutral"):
                    continue  # version-neutral, skip registration

                # Explicit version list from @version("2.0") or @version(["1.0","2.0"])
                for v_str in version_meta.get("versions", []):
                    try:
                        v = strategy.parser.parse(str(v_str))
                        strategy.register_version(v)
                        strategy.register_route_version(
                            v,
                            route.http_method,
                            route.full_path,
                        )
                    except Exception:
                        pass

                # Version range from @version_range("1.0", "3.0")
                min_v = version_meta.get("min_version")
                max_v = version_meta.get("max_version")
                if min_v:
                    with contextlib.suppress(Exception):
                        strategy.register_version(strategy.parser.parse(str(min_v)))
                if max_v:
                    with contextlib.suppress(Exception):
                        strategy.register_version(strategy.parser.parse(str(max_v)))
            else:
                # No route-level version — inherits controller version
                route.version_metadata = None

    def _setup_specula(self):
        """
        Register Specula (the API Observatory) as native Aquilia routes.

        Reads ``integrations.specula`` and injects every SpeculaController
        route via the same CompiledRoute pattern as ``_wire_admin_integration``.
        The SpeculaService and SpeculaConfig are registered as singletons in
        every DI container so the controller is DI-injectable.
        """
        integrations = self.config.get("integrations", {}) or {}
        cfg_raw = integrations.get("specula", {})
        if not cfg_raw or not cfg_raw.get("enabled", True):
            return

        config = SpeculaConfig.from_dict(cfg_raw)

        # Build the singleton service
        cache_svc = getattr(self, "_cache_service", None)
        version_strategy = getattr(self, "_version_strategy", None)
        specula_svc = SpeculaService(
            router=self.controller_router,
            config=config,
            cache=cache_svc,
            version_strategy=version_strategy,
        )

        # Register service + config in every DI container as singletons
        try:
            for container in self.runtime.di_containers.values():
                container.register(ValueProvider(specula_svc, SpeculaService, scope="singleton"))
                container.register(ValueProvider(config, SpeculaConfig, scope="singleton"))
        except Exception as exc:  # noqa: BLE001 — DI registration is best-effort
            self.logger.warning("Specula: DI registration failed: %s", exc)

        # Instantiate the controller (holds the service directly)
        controller = SpeculaController(service=specula_svc, config=config)

        # The application's route count, captured before Specula registers
        # its own documentation endpoints -- reporting those here made the
        # boot line claim the app had ~4 routes when `aq inspect routes`
        # correctly reported dozens.
        app_route_count = sum(len(routes) for routes in self.controller_router.routes_by_method.values())

        pc = PatternCompiler()
        registered = 0
        for method, path, handler_name in specula_route_table(config):
            handler = getattr(controller, handler_name, None)
            if handler is None:
                continue
            try:
                route = CompiledRoute(
                    controller_class=SpeculaController,
                    controller_metadata=None,
                    route_metadata=RouteMetadata(
                        http_method=method,
                        path_template=path,
                        full_path=path,
                        handler_name=handler_name,
                        tags=["_specula"],
                    ),
                    compiled_pattern=pc.compile(parse_pattern(path)),
                    full_path=path,
                    http_method=method,
                    specificity=1000,
                )
                route.handler = handler
                self.controller_router.routes_by_method.setdefault(method, []).append(route)
                registered += 1
            except Exception as exc:  # noqa: BLE001 — one bad path must not abort startup
                self.logger.warning("Specula: failed to register %s %s: %s", method, path, exc)

        # Rebuild router fast-path indexes to include the new routes
        self.controller_router._initialized = False
        self.controller_router.initialize()

        self._specula_service = specula_svc
        self.logger.info(
            "Specula API Observatory active: UI=%s  JSON=%s  YAML=%s  (documenting %d application routes)",
            config.ui_path,
            config.json_path,
            config.yaml_path,
            app_route_count,
        )

    def _wire_admin_integration(self):
        """
        Wire the AdminController routes into the controller router.

        Reads the admin integration config from ``self.config["integrations"]["admin"]``
        and mounts all AdminController routes using the same CompiledRoute injection
        pattern as ``_setup_specula()``.

        Respects the ``modules`` config to conditionally register only the
        routes for enabled admin modules (ORM, Build, Monitoring, etc.).

        This is the critical bridge between ``Workspace.integrate(Integration.admin(...))``
        and actual HTTP route serving.
        """
        # Check if inspector is enabled
        if hasattr(self.config, "get_inspector_config"):
            _inspector_dict = self.config.get_inspector_config()
        else:
            _inspector_dict = self.config.get("inspector", {}) if hasattr(self.config, "get") else {}
        _inspector_enabled = _inspector_dict.get("enabled")
        if _inspector_enabled is None:
            _inspector_enabled = self._is_debug()
        if _inspector_dict.get("force_enable_in_prod"):
            _inspector_enabled = True

        admin_config = self.config.get("integrations", {}).get("admin")
        # Distinguish an explicit AdminIntegration from the debug-inspector
        # fallback below: the sessions banner is only actionable when the
        # developer actually asked for the admin dashboard. Auto-mounted
        # admin (dev inspector) made every plain dev boot print a scary
        # "Sessions are NOT configured" box for a feature nobody enabled.
        self._admin_explicitly_configured = admin_config is not None
        if admin_config is None:
            if not _inspector_enabled:
                return
            admin_config = {}

        url_prefix = admin_config.get("url_prefix", "/admin") or "/admin"
        url_prefix = url_prefix.rstrip("/")
        site_title = admin_config.get("site_title", "Aquilia Admin")
        auto_discover = admin_config.get("auto_discover", True)

        try:
            from aquilia.admin.controller import AdminController
            from aquilia.admin.site import AdminConfig, AdminSite
            from aquilia.controller.compiler import CompiledRoute
            from aquilia.controller.metadata import RouteMetadata
            from aquilia.patterns import PatternCompiler, parse_pattern

            pc = PatternCompiler()

            # ── Parse AdminConfig from the raw dict ──────────────────────
            parsed_config = AdminConfig.from_dict(admin_config)

            # Configure the AdminSite singleton
            site = AdminSite.default()
            site.title = site_title
            site.url_prefix = url_prefix
            site.admin_config = parsed_config
            site.config = self.config

            # Wire the config into the audit log so it can filter actions
            site.audit_log.admin_config = parsed_config

            if auto_discover:
                site.initialize()

            # Create a controller instance
            ctrl = AdminController(site=site)

            # Helper: check if a module is enabled in the parsed config
            def _mod(name: str) -> bool:
                return bool(parsed_config.is_module_enabled(name))

            # Define all admin routes: (method, path, handler_name, handler_func)
            # Static routes MUST appear before dynamic /{model}/ routes so the
            # router indexes them in _static_routes (O(1) lookup) and they are
            # never shadowed by the <model:str> catch-all.
            #
            # Routes for disabled modules are simply not registered, yielding
            # a 404 -- clean and secure.
            admin_routes = [
                # Always registered (core admin)
                ("GET", f"{url_prefix}/", "dashboard", ctrl.dashboard),
                ("GET", f"{url_prefix}/offline", "offline_page", ctrl.offline_page),
                ("GET", f"{url_prefix}/login", "login_page", ctrl.login_page),
                ("POST", f"{url_prefix}/login", "login_submit", ctrl.login_submit),
                ("GET", f"{url_prefix}/logout", "logout", ctrl.logout),
                ("POST", f"{url_prefix}/logout", "logout_post", ctrl.logout),
            ]

            # Conditionally register module routes
            if _mod("orm"):
                admin_routes.append(("GET", f"{url_prefix}/orm/", "orm_view", ctrl.orm_view))
            if _mod("migrations"):
                admin_routes.append(("GET", f"{url_prefix}/migrations/", "migrations_view", ctrl.migrations_view))
            if _mod("config"):
                admin_routes.append(("GET", f"{url_prefix}/config/", "config_view", ctrl.config_view))
            if _mod("permissions"):
                admin_routes.append(("GET", f"{url_prefix}/permissions/", "permissions_view", ctrl.permissions_view))
                admin_routes.append(
                    ("POST", f"{url_prefix}/permissions/update", "permissions_update", ctrl.permissions_update)
                )
            if _mod("audit"):
                admin_routes.append(("GET", f"{url_prefix}/audit/", "audit_view", ctrl.audit_view))
            if _mod("workspace"):
                admin_routes.append(("GET", f"{url_prefix}/workspace/", "workspace_view", ctrl.workspace_view))
            if _mod("monitoring"):
                admin_routes.append(("GET", f"{url_prefix}/monitoring/", "monitoring_view", ctrl.monitoring_view))
                admin_routes.append(("GET", f"{url_prefix}/monitoring/api/", "monitoring_api", ctrl.monitoring_api))
            if _mod("admin_users"):
                admin_routes.extend(
                    [
                        ("GET", f"{url_prefix}/admin-users/", "admin_users_view", ctrl.admin_users_view),
                        ("POST", f"{url_prefix}/admin-users/create", "admin_users_create", ctrl.admin_users_create),
                        (
                            "POST",
                            f"{url_prefix}/admin-users/toggle-status",
                            "admin_users_toggle_status",
                            ctrl.admin_users_toggle_status,
                        ),
                        (
                            "POST",
                            f"{url_prefix}/admin-users/reset-password",
                            "admin_users_reset_password",
                            ctrl.admin_users_reset_password,
                        ),
                        ("POST", f"{url_prefix}/admin-users/delete", "admin_users_delete", ctrl.admin_users_delete),
                    ]
                )
            if _mod("profile"):
                admin_routes.extend(
                    [
                        ("GET", f"{url_prefix}/profile/", "profile_view", ctrl.profile_view),
                        (
                            "GET",
                            f"{url_prefix}/profile/avatar/<filename:str>",
                            "profile_avatar_serve",
                            ctrl.profile_avatar_serve,
                        ),
                        (
                            "POST",
                            f"{url_prefix}/profile/upload-avatar",
                            "profile_upload_avatar",
                            ctrl.profile_upload_avatar,
                        ),
                        ("POST", f"{url_prefix}/profile/update", "profile_update", ctrl.profile_update),
                        (
                            "POST",
                            f"{url_prefix}/profile/change-password",
                            "profile_change_password",
                            ctrl.profile_change_password,
                        ),
                    ]
                )
            # API Keys management routes
            if _mod("api_keys"):
                admin_routes.extend(
                    [
                        ("GET", f"{url_prefix}/api-keys/", "api_keys_view", ctrl.api_keys_view),
                        ("POST", f"{url_prefix}/api-keys/create", "api_keys_create", ctrl.api_keys_create),
                        ("POST", f"{url_prefix}/api-keys/revoke", "api_keys_revoke", ctrl.api_keys_revoke),
                        ("POST", f"{url_prefix}/api-keys/delete", "api_keys_delete", ctrl.api_keys_delete),
                    ]
                )
            # User Preferences management routes
            if _mod("preferences"):
                admin_routes.extend(
                    [
                        ("GET", f"{url_prefix}/preferences/", "preferences_view", ctrl.preferences_view),
                        ("GET", f"{url_prefix}/preferences/<namespace:str>", "preferences_get", ctrl.preferences_get),
                        ("POST", f"{url_prefix}/preferences/update", "preferences_update", ctrl.preferences_update),
                        ("POST", f"{url_prefix}/preferences/delete", "preferences_delete", ctrl.preferences_delete),
                    ]
                )
            # Containers, Pods, and DevTools routes are ALWAYS registered
            # regardless of whether the module is enabled. The controller
            # handlers themselves check is_module_enabled() and return a
            # styled disabled page when the module is off. This prevents
            # the catch-all /<model:str>/ routes from intercepting these
            # URLs and raising ADMIN_MODEL_NOT_FOUND.
            admin_routes.extend(
                [
                    ("GET", f"{url_prefix}/containers/", "containers_view", ctrl.containers_view),
                    ("GET", f"{url_prefix}/containers/api/", "containers_api", ctrl.containers_api),
                    ("POST", f"{url_prefix}/containers/action/", "containers_action", ctrl.containers_action),
                    ("POST", f"{url_prefix}/containers/inspect/", "containers_inspect", ctrl.containers_inspect),
                    ("POST", f"{url_prefix}/containers/logs/", "containers_logs", ctrl.containers_logs),
                    ("POST", f"{url_prefix}/containers/volume-inspect/", "volume_inspect", ctrl.volume_inspect),
                    ("POST", f"{url_prefix}/containers/network-inspect/", "network_inspect", ctrl.network_inspect),
                    ("POST", f"{url_prefix}/containers/image-inspect/", "image_inspect", ctrl.image_inspect),
                    ("POST", f"{url_prefix}/containers/image-action/", "image_action", ctrl.image_action),
                    ("POST", f"{url_prefix}/containers/compose-action/", "compose_action", ctrl.compose_action),
                    ("POST", f"{url_prefix}/containers/volume-action/", "volume_action", ctrl.volume_action),
                    ("POST", f"{url_prefix}/containers/network-action/", "network_action", ctrl.network_action),
                    # Advanced Docker features
                    ("POST", f"{url_prefix}/containers/disk-usage/", "docker_disk_usage", ctrl.docker_disk_usage),
                    ("POST", f"{url_prefix}/containers/prune/", "docker_prune", ctrl.docker_prune),
                    ("POST", f"{url_prefix}/containers/exec/", "container_exec", ctrl.container_exec),
                    ("POST", f"{url_prefix}/containers/image-history/", "image_history", ctrl.image_history),
                    ("POST", f"{url_prefix}/containers/image-tag/", "image_tag", ctrl.image_tag),
                    ("POST", f"{url_prefix}/containers/export/", "container_export", ctrl.container_export),
                    ("POST", f"{url_prefix}/containers/create-network/", "create_network", ctrl.create_network),
                    ("POST", f"{url_prefix}/containers/create-volume/", "create_volume", ctrl.create_volume),
                    ("POST", f"{url_prefix}/containers/events/", "docker_events", ctrl.docker_events),
                    ("POST", f"{url_prefix}/containers/build/", "docker_build", ctrl.docker_build),
                    ("POST", f"{url_prefix}/containers/top/", "container_top", ctrl.container_top),
                    ("POST", f"{url_prefix}/containers/diff/", "container_diff", ctrl.container_diff),
                    (
                        "POST",
                        f"{url_prefix}/containers/container-stats/",
                        "container_stats_single",
                        ctrl.container_stats_single,
                    ),
                ]
            )
            admin_routes.extend(
                [
                    ("GET", f"{url_prefix}/pods/", "pods_view", ctrl.pods_view),
                    ("GET", f"{url_prefix}/pods/api/", "pods_api", ctrl.pods_api),
                ]
            )
            admin_routes.extend(
                [
                    ("GET", f"{url_prefix}/storage/", "storage_view", ctrl.storage_view),
                    ("GET", f"{url_prefix}/storage/api/", "storage_api", ctrl.storage_api),
                    ("GET", f"{url_prefix}/storage/api/download", "storage_download", ctrl.storage_download),
                    ("POST", f"{url_prefix}/storage/api/upload", "storage_upload", ctrl.storage_upload),
                    ("POST", f"{url_prefix}/storage/api/delete", "storage_delete", ctrl.storage_delete),
                ]
            )

            # DevTools module routes (always registered — disabled page on off)
            admin_routes.extend(
                [
                    ("GET", f"{url_prefix}/query-inspector/", "query_inspector_view", ctrl.query_inspector_view),
                    ("GET", f"{url_prefix}/query-inspector/api/", "query_inspector_api", ctrl.query_inspector_api),
                ]
            )

            # Check if inspector is enabled
            _inspector_has_config = False
            if hasattr(self.config, "has_subsystem"):
                _inspector_has_config = self.config.has_subsystem("inspector")

            if hasattr(self.config, "get_inspector_config"):
                _inspector_dict = self.config.get_inspector_config()
            else:
                _inspector_dict = self.config.get("inspector", {}) if hasattr(self.config, "get") else {}

            if not _inspector_has_config:
                _inspector_enabled = False
            else:
                _inspector_enabled = _inspector_dict.get("enabled")
                if _inspector_enabled is None:
                    _inspector_enabled = self._is_debug()
                if _inspector_dict.get("force_enable_in_prod"):
                    _inspector_enabled = True

            if _inspector_enabled:
                admin_routes.extend(
                    [
                        ("GET", "/__aquilia__/inspector/", "inspector_view_standalone", ctrl.inspector_view),
                        (
                            "GET",
                            "/__aquilia__/inspector/api/traces/",
                            "inspector_traces_api_standalone",
                            ctrl.inspector_traces_api,
                        ),
                        (
                            "POST",
                            "/__aquilia__/inspector/api/traces/{trace_id}/replay/",
                            "inspector_replay_api_standalone",
                            ctrl.inspector_replay_api,
                        ),
                        (
                            "POST",
                            "/__aquilia__/inspector/api/clear/",
                            "inspector_clear_api_standalone",
                            ctrl.inspector_clear_api,
                        ),
                        (
                            "GET",
                            "/__aquilia__/inspector/stream/",
                            "inspector_stream_api_standalone",
                            ctrl.inspector_stream_api,
                        ),
                        (
                            "GET",
                            "/__aquilia__/inspector/devplatform/profile/{request_id}/",
                            "inspector_profile_api_standalone",
                            ctrl.inspector_profile_api,
                        ),
                    ]
                )
            admin_routes.extend(
                [
                    ("GET", f"{url_prefix}/tasks/", "tasks_view", ctrl.tasks_view),
                    ("GET", f"{url_prefix}/tasks/api/", "tasks_api", ctrl.tasks_api),
                ]
            )
            admin_routes.extend(
                [
                    ("GET", f"{url_prefix}/errors/", "errors_view", ctrl.errors_view),
                    ("GET", f"{url_prefix}/errors/api/", "errors_api", ctrl.errors_api),
                ]
            )
            admin_routes.extend(
                [
                    ("GET", f"{url_prefix}/testing/", "testing_view", ctrl.testing_view),
                    ("GET", f"{url_prefix}/testing/api/", "testing_api", ctrl.testing_api),
                ]
            )

            # Mailer routes (always registered — disabled page on off)
            admin_routes.extend(
                [
                    ("GET", f"{url_prefix}/mailer/", "mailer_view", ctrl.mailer_view),
                    ("GET", f"{url_prefix}/mailer/api/", "mailer_api", ctrl.mailer_api),
                    ("POST", f"{url_prefix}/mailer/send-test/", "mailer_send_test", ctrl.mailer_send_test),
                    ("POST", f"{url_prefix}/mailer/health-check/", "mailer_health_check", ctrl.mailer_health_check),
                ]
            )

            # Provider & Deployment routes (always registered — disabled page on off)
            admin_routes.extend(
                [
                    ("GET", f"{url_prefix}/provider/", "provider_view", ctrl.provider_view),
                    ("GET", f"{url_prefix}/provider/api/", "provider_api", ctrl.provider_api),
                    ("GET", f"{url_prefix}/provider/api/logs", "provider_logs_api", ctrl.provider_logs_api),
                    ("POST", f"{url_prefix}/provider/action/", "provider_action", ctrl.provider_action),
                ]
            )

            # Model CRUD routes -- always registered
            # NOTE: Static-suffix routes (export, action, add, search, batch-update,
            # filter-meta) MUST come before the bare /<pk:str> catch-all so the
            # router's static index wins on exact matches.
            admin_routes.extend(
                [
                    # ── Model-level static routes ────────────────────────────────
                    ("GET", f"{url_prefix}/<model:str>/export", "export_view", ctrl.export_view),
                    ("POST", f"{url_prefix}/<model:str>/action", "bulk_action", ctrl.bulk_action),
                    ("POST", f"{url_prefix}/<model:str>/batch-update", "batch_update", ctrl.batch_update),
                    ("GET", f"{url_prefix}/<model:str>/filter-meta", "filter_metadata_api", ctrl.filter_metadata_api),
                    ("GET", f"{url_prefix}/<model:str>/search", "search_api", ctrl.search_api),
                    ("GET", f"{url_prefix}/<model:str>/", "list_view", ctrl.list_view),
                    ("GET", f"{url_prefix}/<model:str>/add", "add_form", ctrl.add_form),
                    ("POST", f"{url_prefix}/<model:str>/add", "add_submit", ctrl.add_submit),
                    # ── Record-level routes ──────────────────────────────────────
                    # History must precede the bare /<pk:str> catch-all.
                    ("GET", f"{url_prefix}/<model:str>/<pk:str>/history", "history_view", ctrl.history_view),
                    ("POST", f"{url_prefix}/<model:str>/<pk:str>/delete", "delete_record", ctrl.delete_record),
                    ("GET", f"{url_prefix}/<model:str>/<pk:str>", "edit_form", ctrl.edit_form),
                    ("POST", f"{url_prefix}/<model:str>/<pk:str>", "edit_submit", ctrl.edit_submit),
                ]
            )

            registered_count = 0
            for method, path, handler_name, handler_func in admin_routes:
                try:
                    # Pre-auth routes (login form, login submit, offline
                    # fallback) must stay reachable when
                    # ``auth.require_auth_by_default`` locks everything
                    # else down (F-AU-01): mark them public in the raw
                    # metadata, the same spelling ``@Public()`` produces.
                    # Logout stays protected.
                    is_pre_auth = (method, path) in {
                        ("GET", f"{url_prefix}/login"),
                        ("POST", f"{url_prefix}/login"),
                        ("GET", f"{url_prefix}/offline"),
                    }
                    route = CompiledRoute(
                        controller_class=AdminController,
                        controller_metadata=None,
                        route_metadata=RouteMetadata(
                            http_method=method,
                            path_template=path,
                            full_path=path,
                            handler_name=handler_name,
                            _raw_metadata={"public": True} if is_pre_auth else {},
                        ),
                        compiled_pattern=pc.compile(parse_pattern(path)),
                        full_path=path,
                        http_method=method,
                        specificity=1000,
                    )
                    route.handler = handler_func
                    self.controller_router.routes_by_method.setdefault(method, []).append(route)
                    registered_count += 1
                except Exception as e:
                    self.logger.warning(f"Failed to register admin route {method} {path}: {e}")

            # Re-initialize the router to rebuild indexes
            self.controller_router._initialized = False
            self.controller_router.initialize()

            # ── Wire task manager into admin site ────────────────────────
            if hasattr(self, "_task_manager") and self._task_manager is not None:
                try:
                    site.set_task_manager(self._task_manager)
                except Exception:
                    pass  # Non-critical

            # ── Wire storage registry into admin site ────────────────────
            try:
                from aquilia.storage.registry import StorageRegistry

                # Try DI container first
                storage_reg = None
                if hasattr(self, "container") and self.container is not None:
                    with contextlib.suppress(Exception):
                        storage_reg = self.container.resolve(StorageRegistry)
                # Fallback: check runtime shared state
                if storage_reg is None and hasattr(self, "runtime"):
                    storage_reg = getattr(self.runtime, "_storage_registry", None)
                if storage_reg is not None:
                    site.set_storage_registry(storage_reg)
            except Exception:
                pass  # Non-critical -- storage admin just shows "unavailable"

            # ── Wire mail service into admin site ────────────────────────
            if hasattr(self, "_mail_service") and self._mail_service is not None:
                try:
                    site.set_mail_service(self._mail_service)
                except Exception:
                    pass  # Non-critical

            # ── Register admin DI providers ──────────────────────────────
            try:
                from aquilia.admin.di_providers import register_admin_providers

                if hasattr(self, "container") and self.container is not None:
                    register_admin_providers(self.container)
            except Exception:
                pass  # DI is optional

            # ── Wire provider services into admin site ───────────────
            if _mod("provider"):
                self._wire_provider_admin_services(site)

            # ── Validate admin prerequisites ─────────────────────────────
            # The admin controller REQUIRES sessions to store the login
            # identity.  Warn loudly if sessions are not configured.
            self._validate_admin_prerequisites()

            # ── Auto-register assets/ as /static if not already served ────
            # The admin templates reference /static/logo.png and
            # /static/favicon.ico.  If the user hasn't mapped an "assets"
            # directory we inject it automatically.
            self._ensure_admin_static_assets()

        except ImportError as e:
            self.logger.warning(f"Admin integration skipped -- missing dependency: {e}")
        except Exception as e:
            self.logger.error(f"Admin integration failed: {e}", exc_info=True)

    def _wire_provider_admin_services(self, site) -> None:
        """
        Auto-discover and wire cloud provider services (RenderClient,
        RenderDeployer, RenderCredentialStore) into the admin site so
        the Provider & Deployment page has live data.

        Tries DI container first, then runtime attributes, then
        direct import of the Render provider module.
        """
        try:
            client = None
            deployer = None
            store = None

            # Try DI container
            if hasattr(self, "container") and self.container is not None:
                try:
                    from aquilia.providers.render import RenderClient

                    client = self.container.resolve(RenderClient)
                except Exception:
                    pass
                try:
                    from aquilia.providers.render import RenderDeployer

                    deployer = self.container.resolve(RenderDeployer)
                except Exception:
                    pass
                try:
                    from aquilia.providers.render import RenderCredentialStore

                    store = self.container.resolve(RenderCredentialStore)
                except Exception:
                    pass

            # Fallback: check runtime shared state
            if hasattr(self, "runtime"):
                if client is None:
                    client = getattr(self.runtime, "_render_client", None)
                if deployer is None:
                    deployer = getattr(self.runtime, "_render_deployer", None)
                if store is None:
                    store = getattr(self.runtime, "_render_credential_store", None)

            # Final fallback: create default credential store (same as CLI)
            # and auto-discover credentials already saved on disk.
            if store is None:
                try:
                    from aquilia.providers.render.store import RenderCredentialStore

                    store = RenderCredentialStore()  # uses <workspace>/.aquilia/providers/render/
                except Exception:
                    pass

            # If we have a store with saved credentials but no client, load & create one
            if store is not None and client is None:
                try:
                    if store.is_configured() and not store.is_expired():
                        _token = store.load()
                        if _token:
                            from aquilia.providers.render.client import RenderClient

                            client = RenderClient(token=_token)
                            try:
                                from aquilia.providers.render.deployer import RenderDeployer
                                from aquilia.providers.render.types import RenderDeployConfig

                                workspace_root = Path.cwd()
                                render_config = RenderDeployConfig()
                                render_config.service_name = "aquilia-app"

                                deployer = RenderDeployer(
                                    client=client,
                                    workspace_root=workspace_root,
                                    config=render_config,
                                )
                            except Exception:
                                pass
                except Exception:
                    pass

            # Wire whatever we found
            if client is not None or deployer is not None or store is not None:
                site.set_provider_services(
                    client=client,
                    deployer=deployer,
                    credential_store=store,
                )

        except ImportError:
            pass
        except Exception as e:
            self.logger.warning("Provider admin wiring failed: %s", e)

    def _validate_admin_prerequisites(self) -> None:
        """
        Validate that admin prerequisites are met.

        The admin controller REQUIRES sessions (or auth, which implies
        sessions) to store the ``_admin_identity`` cookie across
        requests.  If neither is configured we emit a loud warning so
        the developer knows *why* login fails.

        Run ``aq admin check`` before ``aq run`` to catch this early.
        """
        has_session_engine = getattr(self, "_session_engine", None) is not None

        # Only warn when the admin dashboard was explicitly integrated. An
        # admin site auto-mounted for the debug inspector is not something
        # the developer configured, so "sessions not configured" advice for
        # it is boot noise, not a warning.
        if not getattr(self, "_admin_explicitly_configured", False):
            return

        existing_names = {getattr(desc, "name", None) for desc in getattr(self.middleware_stack, "middlewares", [])}
        has_session_mw = "session" in existing_names or "auth" in existing_names

        if has_session_engine or has_session_mw:
            return  # All good

        # ANSI yellow escape codes for terminal colouring
        _Y = "\033[33m"  # yellow
        _B = "\033[1m"  # bold
        _R = "\033[0m"  # reset

        self.logger.warning(
            f"\n"
            f"  {_Y}╔══════════════════════════════════════════════════════════════╗{_R}\n"
            f"  {_Y}║{_R}  {_B}{_Y}ADMIN: Sessions are NOT configured!{_R}                       {_Y}║{_R}\n"
            f"  {_Y}║{_R}                                                            {_Y}║{_R}\n"
            f"  {_Y}║{_R}  The admin dashboard requires sessions to store login      {_Y}║{_R}\n"
            f"  {_Y}║{_R}  state.  Without it, login will redirect in a loop.        {_Y}║{_R}\n"
            f"  {_Y}║{_R}                                                            {_Y}║{_R}\n"
            f"  {_Y}║{_R}  Fix:  Run {_B}'aq admin setup'{_R} to auto-configure              {_Y}║{_R}\n"
            f"  {_Y}║{_R}  Or:   Uncomment .sessions(...) in workspace.py            {_Y}║{_R}\n"
            f"  {_Y}║{_R}  Or:   Enable .integrate(Integration.auth(...))            {_Y}║{_R}\n"
            f"  {_Y}║{_R}                                                            {_Y}║{_R}\n"
            f"  {_Y}║{_R}  Run {_B}'aq admin check'{_R} for a full prerequisites report.     {_Y}║{_R}\n"
            f"  {_Y}╚══════════════════════════════════════════════════════════════╝{_R}"
        )

    def _ensure_admin_static_assets(self) -> None:
        """
        Ensure ``assets/`` directory is served under ``/static`` so that
        the admin templates can reference ``/static/logo.png`` and
        ``/static/favicon.ico``.

        If a ``StaticMiddleware`` is already configured and includes
        the project ``assets/`` dir, this is a no-op.  Otherwise, the
        ``assets/`` directory is added as a fallback lookup path to the
        existing middleware, or a minimal static handler is installed.
        """
        import pathlib

        # Find the project root (CWD or parent of aquilia package)
        candidates = [
            pathlib.Path.cwd() / "assets",
            pathlib.Path(__file__).resolve().parent.parent / "assets",
        ]
        assets_dir = None
        for candidate in candidates:
            if candidate.is_dir():
                assets_dir = candidate.resolve()
                break

        if assets_dir is None:
            return

        # Check if /static already maps to assets/
        existing_mw = getattr(self, "_static_middleware", None)
        if existing_mw is not None:
            # Check if the primary /static directory IS already assets/
            primary_dirs = getattr(existing_mw, "_directories", {})
            if "/static" in primary_dirs and primary_dirs["/static"].resolve() == assets_dir:
                return  # Already mapped

            # Add assets_dir as a fallback directory for /static prefix.
            # StaticMiddleware stores fallbacks in ``_fallback_dirs`` as
            # Dict[str, List[Path]].  When a file is NOT found in the
            # primary directory, it searches these fallbacks in order.
            fallbacks = getattr(existing_mw, "_fallback_dirs", {})
            fb_list = fallbacks.setdefault("/static", [])
            if assets_dir not in fb_list:
                fb_list.append(assets_dir)
            return

        # No static middleware exists -- install a minimal one
        try:
            from aquilia.middleware.builtin.static import StaticMiddleware

            mw = StaticMiddleware(
                directories={"/static": str(assets_dir)},
                cache_max_age=86400,
                etag=True,
                gzip=False,
                brotli=False,
                memory_cache=False,
            )
            self.middleware_stack.add(mw, scope="global", priority=Priority.STATIC, name="static_files")
            self._static_middleware = mw
        except ImportError:
            pass

    def _register_socket_decorator_middleware(self, namespace: str, meta: dict) -> None:
        """Turn ``@Socket`` limit kwargs into real namespace-scoped middleware.

        ``message_rate_limit``, ``max_message_size``, and any ``middleware=[...]``
        given to ``@Socket`` were previously stored on ``RouteMetadata`` and never
        read, so the limits did not exist at runtime. Translating them into
        middleware here keeps the decorator API working while leaving exactly one
        enforcement mechanism.

        ``max_connections`` is not translated: it is an admission decision made
        before a ``Connection`` object exists, so it stays in the handshake.
        """
        stack = getattr(getattr(self, "aquila_sockets", None), "middleware_stack", None)
        if stack is None:
            return

        scope = f"namespace:{namespace}"

        rate_limit = meta.get("message_rate_limit")
        if rate_limit:
            stack.add(
                SocketRateLimitMiddleware(messages_per_second=rate_limit),
                scope=scope,
                priority=12,
                name=f"rate_limit[{namespace}]",
            )

        max_payload = meta.get("max_message_size")
        if max_payload:
            stack.add(
                MessageValidationMiddleware(max_payload_size=max_payload, max_message_size=max_payload),
                scope=scope,
                priority=10,
                name=f"validation[{namespace}]",
            )

        # Explicit instances passed as @Socket(middleware=[...])
        for index, mw in enumerate(meta.get("middleware") or ()):
            try:
                stack.add(
                    mw,
                    scope=scope,
                    priority=50 + index,
                    name=f"{type(mw).__name__}[{namespace}]",
                )
            except Exception as e:
                self.logger.error(
                    "Could not register @Socket middleware %r for %s: %s",
                    mw,
                    namespace,
                    e,
                )

    async def _load_socket_controllers(self):
        """Load and register WebSocket controllers."""
        import inspect

        from aquilia.sockets.runtime import RouteMetadata

        if not hasattr(self, "aquila_sockets"):
            return

        for app_ctx in self.runtime.meta.app_contexts:
            if not hasattr(app_ctx.manifest, "socket_controllers"):
                continue

            for controller_path in app_ctx.manifest.socket_controllers:
                try:
                    cls = self._import_controller_class(controller_path)

                    if not hasattr(cls, "__socket_metadata__"):
                        self.logger.warning(f"Socket controller {controller_path} missing @Socket decorator")
                        continue

                    meta = cls.__socket_metadata__
                    namespace = meta["path"]

                    # Ensure unique namespace
                    if namespace in self.socket_router.routes:
                        self.logger.warning(f"Duplicate socket namespace {namespace}, skipping {controller_path}")
                        continue

                    handlers = {}
                    schemas = {}
                    guards = []

                    # Scan methods
                    for _name, method in inspect.getmembers(cls, inspect.isfunction):
                        if hasattr(method, "__socket_handler__"):
                            h_meta = method.__socket_handler__
                            h_type = h_meta.get("type")

                            if h_type in ("event", "subscribe", "unsubscribe"):
                                event = h_meta.get("event")
                                handlers[event] = method
                                if h_meta.get("schema"):
                                    schemas[event] = h_meta.get("schema")
                            elif h_type == "guard":
                                # Instantiate guard from method-level @Guard decorator
                                guard_class = h_meta.get("guard_class")
                                guard_kwargs = h_meta.get("guard_kwargs", {})
                                if guard_class:
                                    try:
                                        guard_instance = guard_class(**guard_kwargs)
                                        guards.append(guard_instance)
                                    except Exception as ge:
                                        self.logger.warning(f"Failed to instantiate guard {guard_class}: {ge}")

                    # Also instantiate class-level guards from metadata if present
                    if meta.get("guards"):
                        for guard_spec in meta["guards"]:
                            if isinstance(guard_spec, type):
                                try:
                                    guards.append(guard_spec())
                                except Exception as ge:
                                    self.logger.warning(f"Failed to instantiate class guard {guard_spec}: {ge}")
                            elif callable(guard_spec):
                                guards.append(guard_spec)

                    # Use the @Socket path as the pattern (supports Aquilia patterns like /:id)
                    path_pattern = meta.get("path", namespace)

                    route_meta = RouteMetadata(
                        namespace=namespace,
                        path_pattern=path_pattern,
                        controller_class=cls,
                        handlers=handlers,
                        schemas=schemas,
                        guards=guards,
                        allowed_origins=meta.get("allowed_origins"),
                        max_connections=meta.get("max_connections"),
                        message_rate_limit=meta.get("message_rate_limit"),
                        max_message_size=meta.get("max_message_size", 1024 * 1024),
                        app_name=app_ctx.name,
                    )

                    self.socket_router.register(namespace, route_meta)
                    self._register_socket_decorator_middleware(namespace, meta)

                    # Create singleton instance (controllers should be stateless generally,
                    # or manage state via Connection object)
                    # We try to inject deps from app container if available
                    instance = None
                    app_container = self.runtime.di_containers.get(app_ctx.name)

                    if app_container:
                        # Ensure controller is registered
                        if not app_container.is_registered(cls):
                            from aquilia.di.providers import ClassProvider

                            provider = ClassProvider(cls, scope="singleton")
                            app_container.register(provider)

                        # Resolve with dependencies (async)
                        instance = await app_container.resolve_async(cls)
                    else:
                        instance = cls()

                    # Ensure namespace and adapter are injected
                    instance.namespace = namespace
                    instance.adapter = self.aquila_sockets.adapter

                    self.aquila_sockets.controller_instances[namespace] = instance

                except Exception as e:
                    self.logger.error(
                        f"Error loading socket controller {controller_path} from {app_ctx.name}: {e}", exc_info=True
                    )

    async def _load_starter_controller(self):
        """Auto-load starter.py controller from workspace root.

        Loading strategy (v2.1):
        1. If the workspace declares ``.starter("starter")``, load that
           file unconditionally (debug or prod -- user chose to keep it).
        2. Legacy fallback: if debug mode is enabled and ``starter.py``
           exists in the working directory, load it automatically.

        The starter controller is skipped if another controller has
        already registered ``GET /``.
        """
        import importlib.util

        # ── Determine starter source ──
        starter_module_name = None

        # v2.1: Check workspace config for .starter() declaration
        if hasattr(self, "config") and self.config:
            try:
                ws_dict = self.config.to_dict() if hasattr(self.config, "to_dict") else {}
                starter_module_name = ws_dict.get("starter")
            except Exception:
                pass

        # Resolve starter path
        starter_path = None
        if starter_module_name:
            candidate = Path.cwd() / f"{starter_module_name}.py"
            if candidate.exists():
                starter_path = candidate
        elif self._is_debug():
            # Legacy: auto-load starter.py in debug mode
            candidate = Path.cwd() / "starter.py"
            if candidate.exists():
                starter_path = candidate
                starter_module_name = "starter"

        if starter_path is None:
            return None

        # Check if any existing route already handles GET /
        try:
            existing_match = await self.controller_router.match("/", "GET", {})
            if existing_match:
                return None
        except Exception:
            pass

        try:
            spec = importlib.util.spec_from_file_location(starter_module_name, str(starter_path))
            if spec is None or spec.loader is None:
                return None
            module = importlib.util.module_from_spec(spec)
            # Register in sys.modules so inspect.getfile() can resolve
            # the class back to its source file.
            import sys as _sys

            _sys.modules[starter_module_name] = module
            spec.loader.exec_module(module)

            # Find Controller subclasses in the module
            from aquilia.controller import Controller

            for attr_name in dir(module):
                obj = getattr(module, attr_name)
                if isinstance(obj, type) and issubclass(obj, Controller) and obj is not Controller:
                    compiled = self.controller_compiler.compile_controller(
                        obj,
                        base_prefix=None,
                    )
                    # Tag routes so DI can fall back gracefully
                    for route in compiled.routes:
                        route.app_name = "__starter__"
                    self.controller_router.add_controller(compiled)
                    return compiled

        except Exception as e:
            self.logger.warning(f"Could not load starter controller: {e}")

        return None

    def _import_controller_class(self, controller_path: str) -> type:
        """
        Import controller class from path.

        Args:
            controller_path: Import path in format "module.path:ClassName"

        Returns:
            Controller class

        Raises:
            ImportError: If module or class cannot be imported
            TypeError: If imported object is not a class
        """

        if ":" not in controller_path:
            raise ConfigInvalidFault(
                key="controller_path",
                reason=(f"Invalid controller path '{controller_path}': Expected format 'module.path:ClassName'"),
            )

        try:
            module_path, class_name = controller_path.rsplit(":", 1)
            module = importlib.import_module(module_path)
            controller_class = getattr(module, class_name)

            if not isinstance(controller_class, type):
                raise ConfigInvalidFault(
                    key="controller_path",
                    reason=(f"{controller_path} resolved to {type(controller_class).__name__}, expected a class"),
                )

            return controller_class

        except ImportError as e:
            raise ImportError(f"Failed to import module '{module_path}' for controller {controller_path}: {e}") from e
        except AttributeError as e:
            raise ImportError(f"Class '{class_name}' not found in module '{module_path}': {e}") from e

    def _register_fault_handlers(self):
        """Register fault handlers from manifests."""

        for app_ctx in self.runtime.meta.app_contexts:
            # Check for faults config in manifest
            manifest = app_ctx.manifest
            if not manifest or not hasattr(manifest, "faults") or not manifest.faults:
                continue

            fault_config = manifest.faults
            if not hasattr(fault_config, "handlers"):
                continue

            for handler_cfg in fault_config.handlers:
                try:
                    handler_path = handler_cfg.handler_path
                    if ":" in handler_path:
                        mod_path, attr_name = handler_path.split(":", 1)
                    elif "." in handler_path:
                        mod_path, attr_name = handler_path.rsplit(".", 1)
                    else:
                        self.logger.error(f"Invalid handler path format: {handler_path}")
                        continue

                    mod = importlib.import_module(mod_path)
                    handler_obj = getattr(mod, attr_name)

                    handler_instance = handler_obj() if isinstance(handler_obj, type) else handler_obj

                    self.fault_engine.register_app(app_ctx.name, handler_instance)
                except Exception as e:
                    self.logger.error(
                        f"Failed to register fault handler {handler_cfg.handler_path} for app {app_ctx.name}: {e}"
                    )

    async def _register_models(self) -> None:
        """
        Register models discovered by the Aquilary pipeline.

        Uses manifest-driven discovery (AppContext.models) populated by
        RuntimeRegistry.perform_autodiscovery() and explicit manifest
        declarations.  Also scans global ``models/`` and ``modules/``
        directories as a fallback for workspace-level model files.

        Lifecycle:
        1. Collect model paths from AppContexts + global scan
        2. Import Python model modules
        3. Configure database from manifest DatabaseConfig or config
        4. Optionally create tables / run migrations
        5. Register AquiliaDatabase + registries in all DI containers
        """

        try:
            from aquilia.db.engine import AquiliaDatabase, configure_database, set_database  # noqa: F401
            from aquilia.models.base import Model, ModelRegistry
        except ImportError:
            return

        # ── Phase 1: Collect model paths ──────────────────────────────────
        model_files: list[Path] = []
        workspace_root = self._workspace_root()

        # 1a. From AppContexts (populated by Aquilary auto-discovery + manifests)
        for ctx in self.runtime.meta.app_contexts:
            for model_path in ctx.models:
                p = Path(model_path)
                if p.is_file() and p not in model_files:
                    model_files.append(p)

        # 1b. Global fallback scan (workspace-level models/ and modules/)
        for search_dir in [workspace_root / "models", workspace_root / "modules"]:
            if search_dir.is_dir():
                # Only pick up Python files that are inside a "models" directory
                # or are themselves named "models.py" -- never controllers/services/etc.
                for pyf in search_dir.rglob("*.py"):
                    # Skip private files (e.g. _helpers.py) but NOT __init__.py
                    if pyf.name.startswith("_") and pyf.name != "__init__.py":
                        continue
                    # Accept: models.py, or any .py inside a models/ package
                    is_model_file = pyf.stem == "models" or "models" in pyf.parent.parts
                    if not is_model_file:
                        continue
                    if pyf not in model_files:
                        model_files.append(pyf)

        py_files = [f for f in model_files if f.suffix == ".py"]

        # ── Phase 2: Import and register Python models ───────────────────
        import importlib.util
        import sys

        py_count = 0

        for py_path in py_files:
            try:
                # Try package-aware import first (supports relative imports).
                # Compute a dotted module name relative to the workspace root.
                try:
                    rel = py_path.relative_to(workspace_root)
                except ValueError:
                    rel = None

                if rel is not None:
                    # e.g. modules/products/models/__init__.py → modules.products.models
                    parts = list(rel.with_suffix("").parts)
                    if parts and parts[-1] == "__init__":
                        parts = parts[:-1]
                    dotted = ".".join(parts)

                    # Ensure workspace root is on sys.path
                    ws_str = str(workspace_root)
                    if ws_str not in sys.path:
                        sys.path.insert(0, ws_str)

                    # Ensure parent packages exist in sys.modules
                    for i in range(1, len(parts)):
                        parent_dotted = ".".join(parts[:i])
                        if parent_dotted not in sys.modules:
                            parent_path = workspace_root / Path(*parts[:i])
                            init_file = parent_path / "__init__.py"
                            if init_file.is_file():
                                parent_spec = importlib.util.spec_from_file_location(
                                    parent_dotted, str(init_file), submodule_search_locations=[str(parent_path)]
                                )
                                if parent_spec and parent_spec.loader:
                                    parent_mod = importlib.util.module_from_spec(parent_spec)
                                    sys.modules[parent_dotted] = parent_mod
                                    try:
                                        parent_spec.loader.exec_module(parent_mod)
                                    except Exception:
                                        pass  # parent init may fail; that's ok
                            else:
                                # Create a namespace package stub
                                import types

                                ns_mod = types.ModuleType(parent_dotted)
                                ns_mod.__path__ = [str(parent_path)]
                                ns_mod.__package__ = parent_dotted
                                sys.modules[parent_dotted] = ns_mod

                    # Now import the actual model module
                    mod = sys.modules[dotted] if dotted in sys.modules else importlib.import_module(dotted)
                else:
                    # Fallback: file outside workspace, use spec_from_file_location
                    module_name = f"_aquilia_models_{py_path.stem}_{id(py_path)}"
                    spec = importlib.util.spec_from_file_location(module_name, str(py_path))
                    if spec is None or spec.loader is None:
                        continue
                    mod = importlib.util.module_from_spec(spec)
                    spec.loader.exec_module(mod)

                # Models self-register via metaclass; count them
                for attr_name in dir(mod):
                    attr = getattr(mod, attr_name)
                    if isinstance(attr, type) and issubclass(attr, Model) and attr is not Model:
                        py_count += 1
            except Exception as e:
                self.logger.warning(f"Failed to import {py_path}: {e}")

        # ── Phase 3: Resolve database configuration ───────────────────────
        db_url = None
        auto_create = False
        auto_migrate = False
        migrations_dir = "migrations"

        # 3a. Manifest-level database config is deprecated and ignored.
        # Database must be configured at workspace/integration level.
        for ctx in self.runtime.meta.app_contexts:
            manifest = ctx.manifest
            if manifest and hasattr(manifest, "database") and manifest.database:
                self.logger.warning(
                    "AppManifest.database in '%s' is deprecated and ignored. "
                    "Configure database via Workspace.database() / Integration.database().",
                    ctx.name,
                )

        # 3b. Resolve config dict (Workspace.database() / Integration.database())
        explicit_auto_migrate_false = False
        if hasattr(self.config, "get"):
            db_url = self.config.get("database.url", None)
            auto_create = self.config.get("database.auto_create", False)
            raw_auto_mig = self.config.get("database.auto_migrate", None)
            if raw_auto_mig is False:
                explicit_auto_migrate_false = True
            auto_migrate = bool(raw_auto_mig)
        elif hasattr(self.config, "to_dict"):
            cfg_dict = self.config.to_dict()
            db_section = cfg_dict.get("database", {})
            db_url = db_section.get("url")
            auto_create = db_section.get("auto_create", False)
            raw_auto_mig = db_section.get("auto_migrate", None)
            if raw_auto_mig is False:
                explicit_auto_migrate_false = True
            auto_migrate = bool(raw_auto_mig)

        env_auto_mig = os.environ.get("AQUILIA_AUTO_MIGRATE", "").strip()
        if env_auto_mig in ("1", "true", "yes"):
            auto_migrate = True
            explicit_auto_migrate_false = False
        elif env_auto_mig in ("0", "false", "no"):
            auto_migrate = False
            explicit_auto_migrate_false = True

        # ── Phase 3b: Startup guard -- warn if DB missing / stale ────────
        if db_url and not auto_migrate:
            try:
                from aquilia.models.startup_guard import check_db_ready

                check_db_ready(
                    db_url=db_url,
                    migrations_dir=migrations_dir,
                    auto_migrate=auto_migrate,
                    auto_create=auto_create,
                )
            except Exception as exc:
                self.logger.warning(f"Startup-guard check skipped: {exc}")

        # ── Phase 4: Connect and create tables ────────────────────────────
        if db_url:
            db = configure_database(db_url)
            await db.connect()
            self._database = db

            # Wire database to ModelRegistry
            if ModelRegistry._models:
                ModelRegistry.set_database(db)

            # Strictly respect auto_migrate=False: NO table creation or migration execution
            # when auto_migrate is explicitly False.
            if explicit_auto_migrate_false:
                pass
            elif auto_migrate:
                mdir = Path(migrations_dir)
                has_migrations = mdir.exists() and any(mdir.glob("*.py"))

                if auto_create and not has_migrations:
                    if ModelRegistry._models:
                        await ModelRegistry.create_tables()
                else:
                    try:
                        from aquilia.models.migration import MigrationEngine

                        await MigrationEngine(migrations_dir).migrate(db)
                    except Exception as e:
                        self.logger.warning(f"Auto-migration failed: {e}")
            elif auto_create:
                if ModelRegistry._models:
                    await ModelRegistry.create_tables()

            # ── Phase 5: Register in DI containers ────────────────────────

            for container in self.runtime.di_containers.values():
                with contextlib.suppress(ValueError, Exception):
                    container.register(
                        ValueProvider(
                            value=db,
                            token=AquiliaDatabase,
                            scope="app",
                        )
                    )

                if ModelRegistry._models:
                    with contextlib.suppress(ValueError, Exception):
                        container.register(
                            ValueProvider(
                                value=ModelRegistry,
                                token=ModelRegistry,
                                scope="app",
                            )
                        )

        else:
            self._database = None

    def _workspace_root(self):
        """Resolve workspace root deterministically (independent of process cwd)."""

        configured = os.environ.get("AQUILIA_WORKSPACE", "").strip()
        if configured:
            return Path(configured).resolve()
        return Path.cwd().resolve()

    def _validate_manifest_model_registry(self) -> None:
        """
        Fail fast if manifest-declared models are not present in ModelRegistry.

        This prevents serving traffic with a partially initialized model registry.
        """

        registered = ModelRegistry.all_models()

        # Structured diagnostics for observability.
        diagnostics: list[dict[str, Any]] = []
        missing: list[dict[str, str]] = []

        for ctx in self.runtime.meta.app_contexts:
            declared_refs: list[str] = []
            expected_names: list[str] = []

            for model_ref in ctx.models:
                if isinstance(model_ref, str):
                    ref = model_ref
                elif hasattr(model_ref, "class_path"):
                    ref = str(model_ref.class_path)
                else:
                    ref = str(model_ref)

                declared_refs.append(ref)

                # Validate explicit class refs directly.
                if ":" not in ref or ref.endswith(".py"):
                    continue

                module_path, class_name = ref.split(":", 1)
                expected_names.append(class_name)

                try:
                    module = importlib.import_module(module_path)
                except Exception as exc:
                    raise ModelRegistrationFault(
                        model_name=class_name,
                        reason=f"Failed importing manifest model module '{module_path}': {exc}",
                        metadata={"app": ctx.name, "model_ref": ref},
                    ) from exc

                model_cls = getattr(module, class_name, None)
                if not isinstance(model_cls, type) or not issubclass(model_cls, Model):
                    raise ModelRegistrationFault(
                        model_name=class_name,
                        reason=f"Manifest model ref '{ref}' is not a Model subclass",
                        metadata={"app": ctx.name, "model_ref": ref},
                    )

                if ModelRegistry.get(class_name) is None:
                    missing.append({"app": ctx.name, "model": class_name, "ref": ref})

            # Useful inventory in logs, even if app_label metadata is absent.
            module_prefix = f"modules.{ctx.name}."
            module_registered = sorted(
                model_name
                for model_name, model_cls in registered.items()
                if getattr(model_cls, "__module__", "").startswith(module_prefix)
            )
            diagnostics.append(
                {
                    "app": ctx.name,
                    "declared": sorted(expected_names),
                    "registered": module_registered,
                    "declared_refs": sorted(declared_refs),
                }
            )

        if missing:
            first = missing[0]
            raise ModelRegistrationFault(
                model_name=first["model"],
                reason=(
                    "Manifest-declared model missing from registry at startup. "
                    f"Missing={missing}; Registered={sorted(registered.keys())}"
                ),
                metadata={"missing": missing, "registered_models": sorted(registered.keys())},
            )

    async def startup(self):
        """
        Execute startup sequence with Aquilary lifecycle management.

        Flow:
        1. Load and compile controllers from manifests
        2. Compile routes (includes service/effect registration)
        3. Start lifecycle coordinator (runs app startup hooks in dependency order)
        4. Log registered routes and apps
        5. Server ready

        This method is idempotent and thread-safe.
        """
        import time as _time

        # Prevent duplicate startup
        if self._startup_complete:
            return

        # Initialize lock in async context if needed
        if self._startup_lock is None:
            import asyncio

            self._startup_lock = asyncio.Lock()

        async with self._startup_lock:
            # Double-check after acquiring lock
            if self._startup_complete:
                return

            _boot_t0 = _time.monotonic()

            # Step 0: Perform runtime auto-discovery
            self.runtime.perform_autodiscovery()

            # Step 1: Load and compile controllers
            await self._load_controllers()

            # Step 1.5: Wire admin integration (if configured)
            self._wire_admin_integration()

            # Step 2: Compile routes (includes service registration and handler wrapping)
            self.runtime.compile_routes()

            # Step 3: Start lifecycle (runs app startup hooks in dependency order)
            try:
                await self.coordinator.startup()
            except Exception as e:
                from aquilia.lifecycle import LifecycleError

                self.logger.error(f"Lifecycle startup failed: {e}")
                raise LifecycleError(f"Startup failed: {e}") from e

            await self._register_models()

            # Step 3.15: Verify manifest model registration completeness
            self._validate_manifest_model_registry()

            # Step 3.2: Start mail subsystem (connect providers)
            if hasattr(self, "_mail_service") and self._mail_service is not None:
                try:
                    await self._mail_service.on_startup()
                except Exception as e:
                    self.logger.error(f"Mail startup failed: {e}")
                    # Non-fatal -- app can run without mail

            # Step 3.25: Start admin lifecycle (audit log, cache, cleanup tasks).
            # _wire_admin_integration registers routes; the lifecycle hooks were
            # never invoked, so admin's audit log and rate-limit cleanup task
            # never started. Gated on the same config key the wiring reads.
            admin_config = self.config.get("integrations", {}).get("admin") if hasattr(self.config, "get") else None
            if admin_config is not None:
                try:
                    from aquilia.admin import get_admin_subsystems

                    self._admin_subsystems = get_admin_subsystems()
                    await self._admin_subsystems.lifecycle.on_startup(self.config, self._get_base_container())
                except Exception as e:
                    self._admin_subsystems = None
                    self.logger.warning(f"Admin lifecycle startup failed: {e}")
                    # Non-fatal -- admin routes still serve; background upkeep is off

            # Step 3.3: Start background task manager
            if hasattr(self, "_task_manager") and self._task_manager is not None:
                if getattr(self, "_task_auto_start", True):
                    try:
                        await self._task_manager.start()
                    except Exception as e:
                        self.logger.error(f"Task manager startup failed: {e}")
                        # Non-fatal -- app can run without background tasks
                else:
                    self.logger.info(
                        "Task manager created but auto_start=False; call TaskManager.start() to begin processing."
                    )

            # Step 3.5: Register effects from manifests and initialize providers
            self.runtime._register_effects()
            try:
                from aquilia.effects import EffectRegistry

                # Retrieve the SAME EffectRegistry from DI (registered in __init__)
                base_container = self._get_base_container()
                try:
                    effect_registry = await base_container.resolve_async(EffectRegistry, optional=True)
                except Exception:
                    effect_registry = None

                if effect_registry is None:
                    effect_registry = EffectRegistry()

                # Auto-register core default effect providers if integrated and not explicitly registered
                try:
                    from aquilia.effects import CacheProvider, DBTxProvider, StorageProvider, TaskQueueProvider

                    db_config = self.config.get_database_config()
                    if db_config and db_config.get("url"):
                        if "DBTx" not in effect_registry.providers:
                            effect_registry.register("DBTx", DBTxProvider(db_config["url"]))
                        if "db" not in effect_registry.providers:
                            effect_registry.register("db", DBTxProvider(db_config["url"]))

                    if hasattr(self, "_cache_service") and self._cache_service is not None:
                        if "Cache" not in effect_registry.providers:
                            effect_registry.register("Cache", CacheProvider(cache_service=self._cache_service))
                        if "cache" not in effect_registry.providers:
                            effect_registry.register("cache", CacheProvider(cache_service=self._cache_service))

                    if hasattr(self, "_task_manager") and self._task_manager is not None:
                        if "Queue" not in effect_registry.providers:
                            effect_registry.register("Queue", TaskQueueProvider(task_manager=self._task_manager))
                        if "queue" not in effect_registry.providers:
                            effect_registry.register("queue", TaskQueueProvider(task_manager=self._task_manager))

                    storage_config = self.config.get_storage_config()
                    local_root = None
                    if storage_config:
                        backends = storage_config.get("backends")
                        if isinstance(backends, list):
                            for b in backends:
                                if isinstance(b, dict) and (b.get("backend") == "local" or b.get("alias") == "local"):
                                    local_root = b.get("root")
                                    if local_root:
                                        break
                        elif isinstance(backends, dict):
                            local_cfg = backends.get("local")
                            if isinstance(local_cfg, dict):
                                local_root = local_cfg.get("root")

                    if local_root:
                        storage_reg = getattr(self, "_storage_registry", None)
                        if "Storage" not in effect_registry.providers:
                            effect_registry.register(
                                "Storage", StorageProvider(local_root, storage_registry=storage_reg)
                            )
                        if "storage" not in effect_registry.providers:
                            effect_registry.register(
                                "storage", StorageProvider(local_root, storage_registry=storage_reg)
                            )
                except Exception as auto_reg_err:
                    self.logger.warning(f"Failed to auto-register core default effect providers: {auto_reg_err}")

                await effect_registry.initialize_all()
                self._effect_registry = effect_registry

                # Wire effect registry into controller engine for FlowPipeline
                if hasattr(self, "controller_engine") and self.controller_engine:
                    self.controller_engine.effect_registry = effect_registry
            except Exception:
                self._effect_registry = None

            # Step 3.6: Initialize cache subsystem (connect backend)
            if hasattr(self, "_cache_service") and self._cache_service is not None:
                try:
                    await self._cache_service.initialize()
                except Exception as e:
                    self.logger.error(f"Cache startup failed: {e}")
                    # Non-fatal -- app can run without cache

            # Step 3.7: Initialize storage subsystem (create dirs, connect backends)
            if hasattr(self, "_storage_registry") and self._storage_registry is not None:
                try:
                    await self._storage_registry.initialize_all()
                except Exception as e:
                    self.logger.error(f"Storage startup failed: {e}")
                    # Non-fatal -- app can run without storage

            # Step 3.75: Open vector stores (priority 28 -- after storage, which
            # may own the path a store lives under; before the database, which
            # nothing here depends on). Fatal when stores are declared: see
            # _setup_vectordb.
            await self._setup_vectordb()

            # Step 3.8: Start the filesystem thread pool
            if getattr(self, "_filesystem", None) is not None:
                try:
                    await self._filesystem.initialize()
                except Exception as e:
                    self.logger.error(f"Filesystem startup failed: {e}")
                    # Non-fatal -- app can run without the filesystem facade

            # Step 4: Gather route/service counts for health registration
            routes = self.controller_router.get_routes()

            total_services = sum(len(container._providers) for container in self.runtime.di_containers.values())

            # Mark startup complete
            self._startup_complete = True
            _startup_ms = (_time.monotonic() - _boot_t0) * 1000

            # v2: Register subsystem health statuses
            self.health_registry.register(
                "aquilary",
                HealthStatus(
                    name="aquilary",
                    status=SubsystemStatus.HEALTHY,
                    message=f"{len(self.runtime.meta.app_contexts)} apps loaded",
                ),
            )
            self.health_registry.register(
                "routing",
                HealthStatus(
                    name="routing",
                    status=SubsystemStatus.HEALTHY,
                    message=f"{len(routes) if routes else 0} routes compiled",
                ),
            )
            self.health_registry.register(
                "di",
                HealthStatus(
                    name="di",
                    status=SubsystemStatus.HEALTHY,
                    message=f"{total_services} services registered",
                ),
            )
            if hasattr(self, "_cache_service") and self._cache_service is not None:
                cache_ok = await self._cache_service.health_check()
                self.health_registry.register(
                    "cache",
                    HealthStatus(
                        name="cache",
                        status=SubsystemStatus.HEALTHY if cache_ok else SubsystemStatus.UNHEALTHY,
                        message=f"backend={self._cache_service.backend.name}",
                    ),
                )
            if hasattr(self, "_storage_registry") and self._storage_registry is not None:
                await self._register_storage_health(self._storage_registry)
            if getattr(self, "_filesystem", None) is not None:
                fs_health = await self._filesystem.health_check()
                fs_ok = fs_health.get("status") == "healthy"
                self.health_registry.register(
                    "filesystem",
                    HealthStatus(
                        name="filesystem",
                        status=SubsystemStatus.HEALTHY if fs_ok else SubsystemStatus.UNHEALTHY,
                        message=f"pool_max_threads={fs_health.get('pool_max_threads')}",
                    ),
                )
            if hasattr(self, "_mail_service") and self._mail_service is not None:
                self.health_registry.register(
                    "mail",
                    HealthStatus(
                        name="mail",
                        status=SubsystemStatus.HEALTHY,
                    ),
                )
            if hasattr(self, "_task_manager") and self._task_manager is not None:
                self.health_registry.register(
                    "tasks",
                    HealthStatus(
                        name="tasks",
                        status=SubsystemStatus.HEALTHY,
                        message=f"{self._task_manager.num_workers} workers running",
                    ),
                )
            if hasattr(self, "_error_tracker") and self._error_tracker is not None:
                self.health_registry.register(
                    "error_tracker",
                    HealthStatus(
                        name="error_tracker",
                        status=SubsystemStatus.HEALTHY,
                        message="Monitoring faults",
                    ),
                )

    async def shutdown(self):
        """
        Execute shutdown sequence with Aquilary lifecycle management.

        Flow:
        1. Stop lifecycle coordinator (runs app shutdown hooks in reverse order)
        2. Cleanup DI containers
        3. Finalize effects
        4. Disconnect database

        This method is idempotent and safe to call multiple times.
        """
        if not self._startup_complete:
            return  # Nothing to shut down

        # Run lifecycle shutdown hooks
        await self.coordinator.shutdown()

        # Shutdown singleton controllers (on_shutdown hooks) before the DI
        # containers they were resolved from are torn down
        if getattr(self, "controller_factory", None) is not None:
            try:
                await self.controller_factory.shutdown()
            except Exception as e:
                self.logger.warning(f"Error shutting down controller factory: {e}")

        # Shutdown mail subsystem
        if hasattr(self, "_mail_service") and self._mail_service is not None:
            try:
                await self._mail_service.on_shutdown()
            except Exception as e:
                self.logger.warning(f"Error shutting down mail subsystem: {e}")

        # Shutdown admin lifecycle (flush audit log, sweep rate limiter)
        if getattr(self, "_admin_subsystems", None) is not None:
            try:
                await self._admin_subsystems.lifecycle.on_shutdown(self.config, self._get_base_container())
            except Exception as e:
                self.logger.warning(f"Error shutting down admin lifecycle: {e}")

        # Shutdown background task manager
        if hasattr(self, "_task_manager") and self._task_manager is not None:
            try:
                await self._task_manager.stop()
            except Exception as e:
                self.logger.warning(f"Error shutting down task manager: {e}")

        # Shutdown cache subsystem
        if hasattr(self, "_cache_service") and self._cache_service is not None:
            try:
                await self._cache_service.shutdown()
            except Exception as e:
                self.logger.warning(f"Error shutting down cache subsystem: {e}")

        # Shutdown vector stores before storage: a store may live under a
        # storage-managed path, and closing releases the elips writer lock and
        # checkpoints pending writes.
        if getattr(self, "_vectordb", None) is not None:
            try:
                await self._vectordb.shutdown()
            except Exception as e:
                self.logger.warning(f"Error shutting down vector database: {e}")

        # Shutdown storage subsystem
        if hasattr(self, "_storage_registry") and self._storage_registry is not None:
            try:
                await self._storage_registry.shutdown_all()
            except Exception as e:
                self.logger.warning(f"Error shutting down storage subsystem: {e}")
            finally:
                shutdown_executor()

        # Shutdown filesystem subsystem
        if getattr(self, "_filesystem", None) is not None:
            try:
                await self._filesystem.shutdown()
            except Exception as e:
                self.logger.warning(f"Error shutting down filesystem subsystem: {e}")

        # Cleanup DI containers
        for app_name, container in self.runtime.di_containers.items():
            try:
                await container.shutdown()
            except Exception as e:
                self.logger.warning(f"Error cleaning up container for '{app_name}': {e}")

        # Finalize effect providers
        if hasattr(self, "_effect_registry") and self._effect_registry:
            try:
                await self._effect_registry.finalize_all()
            except Exception as e:
                self.logger.warning(f"Error finalizing effect providers: {e}")

        # Shutdown WebSocket runtime
        if hasattr(self, "aquila_sockets") and self.aquila_sockets:
            try:
                await self.aquila_sockets.shutdown()
            except Exception as e:
                self.logger.warning(f"Error shutting down WebSocket runtime: {e}")

        # Disconnect database if connected
        if hasattr(self, "_database") and self._database:
            try:
                await self._database.disconnect()
            except Exception as e:
                self.logger.warning(f"Error disconnecting database: {e}")

        # Clear controller router and release native engine resources
        if hasattr(self, "controller_router") and self.controller_router is not None:
            try:
                self.controller_router.clear()
            except Exception as e:
                self.logger.warning(f"Error clearing controller router: {e}")

        # Reset startup state
        self._startup_complete = False

    def get_health(self) -> dict:
        """
        Get current server health status (v2).

        Returns dict suitable for JSON serialization at /health endpoint.
        """
        return self.health_registry.to_dict()

    async def graceful_shutdown(self, timeout: float = 30.0):
        """
        Graceful shutdown sequence (v2).

        1. Stop accepting new connections
        2. Drain in-flight requests (with timeout)
        3. Run standard shutdown hooks
        4. Final cleanup

        Args:
            timeout: Maximum seconds to wait for in-flight requests
        """
        import asyncio

        self._accepting = False

        # Wait for in-flight requests to complete
        if self._inflight_requests > 0:
            deadline = asyncio.get_running_loop().time() + timeout
            while self._inflight_requests > 0:
                if asyncio.get_running_loop().time() > deadline:
                    self.logger.warning(
                        f"Forced shutdown -- {self._inflight_requests} requests still in-flight after {timeout}s"
                    )
                    break
                await asyncio.sleep(0.1)

        # Run standard shutdown
        await self.shutdown()

    def run(
        self,
        host: str | None = None,
        port: int | None = None,
        reload: bool | None = None,
        log_level: str = "info",
        graceful_timeout: float = 30.0,
    ):
        """
        Run the development server with graceful shutdown support.

        Values default to the loaded ``AquilaConfig`` runtime settings,
        falling back to ``127.0.0.1:8000`` if no config is available.

        Args:
            host: Host to bind to (None = from config or 127.0.0.1)
            port: Port to bind to (None = from config or 8000)
            reload: Enable auto-reload (None = from config or False)
            log_level: Logging level
            graceful_timeout: Seconds to wait for in-flight requests on shutdown
        """
        # Resolve from loaded config if not explicitly provided
        rt = self.config.config_data.get("runtime", {})
        host = host if host is not None else rt.get("host", "127.0.0.1")
        port = port if port is not None else rt.get("port", 8000)
        reload = reload if reload is not None else rt.get("reload", False)

        # Setup logging with color support
        class _ColorFmt(logging.Formatter):
            _C = {
                logging.DEBUG: "\033[36m",
                logging.INFO: "\033[32m",
                logging.WARNING: "\033[33m",
                logging.ERROR: "\033[31m",
                logging.CRITICAL: "\033[1;31m",
            }
            _R = "\033[0m"

            def format(self, record):
                c = self._C.get(record.levelno, "")
                m = super().format(record)
                return f"{c}{m}{self._R}" if c else m

        _h = logging.StreamHandler()
        _h.setFormatter(_ColorFmt("%(levelname)-8s | %(name)s -- %(message)s"))
        logging.root.handlers.clear()
        logging.root.addHandler(_h)
        logging.root.setLevel(getattr(logging, log_level.upper()))
        # Silence noisy third-party loggers
        for _noisy in ("python_multipart", "python_multipart.multipart"):
            logging.getLogger(_noisy).setLevel(logging.WARNING)

        try:
            import uvicorn

            from aquilia.cli.commands.run import _build_uvicorn_kwargs

            # Build kwargs from the full runtime config, with explicit
            # overrides taking priority.
            uv_kwargs = _build_uvicorn_kwargs(
                rt,
                overrides={
                    "host": host,
                    "port": port,
                    "reload": reload,
                    "log_level": log_level,
                },
            )

            # uvicorn manages the event loop and lifespan (startup/shutdown)
            # via the ASGI lifespan protocol -- no need to call startup() manually
            uvicorn.run(self.app, **uv_kwargs)

        except ImportError:
            self.logger.error("uvicorn is not installed. Install it with: pip install uvicorn")
            raise

    def get_asgi_app(self):
        """Get the ASGI application for external servers."""
        return self.app

    def lifespan(self):
        """
        ASGI lifespan context manager.

        Use with ASGI servers that support the lifespan protocol::

            server = AquiliaServer(workspace_path)

            async def app(scope, receive, send):
                async with server.lifespan():
                    ...  # handle requests
        """
        from contextlib import asynccontextmanager

        @asynccontextmanager
        async def _lifespan():
            await self.startup()
            try:
                yield self
            finally:
                await self.graceful_shutdown()

        return _lifespan()
