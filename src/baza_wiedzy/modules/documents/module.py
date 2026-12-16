"""Manifest of the documents module: documents, versions, categories, lifecycle."""

from baza_wiedzy.core.registry import MenuItem, ModuleManifest, Permission
from baza_wiedzy.core.web.i18n import N_

manifest = ModuleManifest(
    name="documents",
    version="0.0.0",
    permissions=(
        Permission("documents.read", N_("Search, view and download published documents")),
        Permission(
            "documents.upload",
            N_(
                "Upload documents (they start as drafts); new versions, title, description and "
                "categories of own documents"
            ),
        ),
        Permission("documents.publish", N_("Publish and unpublish own documents")),
        Permission(
            "documents.publish_any",
            N_("Publish and unpublish documents uploaded by others"),
            requires=("documents.read_drafts",),
        ),
        Permission("documents.read_drafts", N_("See and find all drafts")),
        Permission(
            "documents.edit_any",
            N_(
                "New versions, title, description, categories, archive and restore documents "
                "of others"
            ),
            requires=("documents.read_drafts",),
        ),
        Permission(
            "documents.delete",
            N_("Delete versions and documents permanently (duplicates, GDPR/RODO erasure)"),
            requires=("documents.read_drafts",),
        ),
        Permission("categories.manage", N_("Create, rename, delete categories")),
    ),
    menu=(
        MenuItem(
            label=N_("My documents"),
            path="/documents",
            permission="documents.upload",
            order=20,
        ),
        MenuItem(
            label=N_("Categories"),
            path="/admin/categories",
            permission="categories.manage",
            order=35,
            section="admin",
        ),
        MenuItem(
            label=N_("Duplicates"),
            path="/admin/duplicates",
            permission="documents.edit_any",
            order=36,
            section="admin",
        ),
    ),
    routers=(
        "baza_wiedzy.modules.documents.routes:router",
        "baza_wiedzy.modules.documents.admin_routes:router",
        "baza_wiedzy.modules.documents.admin_routes:duplicates_router",
    ),
    templates="baza_wiedzy.modules.documents",
    migrations_branch="documents",
    migrations_path="baza_wiedzy.modules.documents.migrations",
)
