# -*- coding: utf-8 -*-
"""Media export UI and jobs.

The Qt-bound controller is imported lazily so Qt-free submodules (such as
``burnin``) can be imported and unit tested without a Qt binding present.
"""

__all__ = ['ExportJob', 'ExportOptionsDialog']


def __getattr__(name):  # lazy, so importing the package never forces Qt early
    if name == 'ExportJob':
        from .controller import ExportJob
        return ExportJob
    if name == 'ExportOptionsDialog':
        from .dialog import ExportOptionsDialog
        return ExportOptionsDialog
    raise AttributeError(name)
