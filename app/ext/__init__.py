"""Private extension packages for a household deployment.

Nothing in this folder is part of the public repository: ``.gitignore`` excludes it and
``make deploy-home`` copies the private extension repository in. An extension is a
package here exposing ``register(app, templates)``; see ``app/extensions.py``.

An empty folder is the normal state of a fresh checkout and of the Windows build.
"""
