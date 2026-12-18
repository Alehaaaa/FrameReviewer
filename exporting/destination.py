"""Choose the active project's source-images directory without changing it."""
import os


def media_export_directory(maya, source_path):
    fallback = os.path.dirname(os.path.abspath(source_path))
    if maya is None:
        return fallback
    try:
        root = maya.workspace(query=True, rootDirectory=True)
    except (RuntimeError, TypeError, ValueError):
        return fallback
    if not root or not os.path.isdir(root):
        return fallback
    try:
        rule = maya.workspace(fileRuleEntry='sourceImages')
    except (RuntimeError, TypeError, ValueError):
        rule = None
    # Maya can store several semicolon-separated search paths; the first is
    # the project's primary location. Expand Maya workspace variables, too.
    primary = next((p.strip() for p in (rule or '').split(';') if p.strip()), 'sourceimages')
    try:
        path = maya.workspace(expandName=primary) or primary
    except (RuntimeError, TypeError, ValueError):
        path = primary
    path = os.path.expanduser(os.path.expandvars(path))
    return os.path.normpath(os.path.join(root, path))


def existing_parent(path):
    """Closest existing ancestor; do not resolve missing folders into cwd."""
    if not os.path.isabs(path):
        return ''
    path = os.path.normpath(path)
    while not os.path.lexists(path):
        parent = os.path.dirname(path)
        if path == parent:
            return ''
        path = parent
    return path if os.path.isdir(path) else ''
