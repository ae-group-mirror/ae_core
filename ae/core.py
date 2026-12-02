"""
application core API
====================
"""
from __future__ import annotations  # allow type forward references (PEP 563), can be removed in Python 3.14+ (PEP 749)
import datetime
import faulthandler
import importlib
import logging
import logging.config
import os
import shutil
import sys
import tempfile
import threading
import traceback
import weakref

from collections.abc import Callable
from io import StringIO
from typing import Any, TextIO, cast

from ae.base import (                                                                                   # type: ignore
    DATE_TIME_ISO, DEF_ENCODE_ERRORS,
    defuse, dummy_function, extend_file, force_encoding, norm_path,
    os_path_basename, os_path_dirname, os_path_isdir, os_path_isfile, os_path_join, os_path_splitext,
    read_file, to_ascii, write_file)
from ae.system import app_name_guess, build_config_variable_values, os_platform, stack_var              # type: ignore
from ae.paths import (                                                                                  # type: ignore
    PATH_PLACEHOLDERS, add_common_storage_paths, app_data_path, app_docs_path, normalize)
from ae.updater import check_all                                                                        # type: ignore


__version__ = '0.4.90'


# package and permissions handling defaults for all platforms and frameworks
PACKAGE_NAME = stack_var('__name__') or 'unspecified_package'                       #: package name default
PACKAGE_DOMAIN = 'org.test'                                                         #: package domain default
PERMISSIONS = 'INTERNET,VIBRATE,READ_EXTERNAL_STORAGE,WRITE_EXTERNAL_STORAGE,MANAGE_EXTERNAL_STORAGE'
if os_path_isfile('buildozer.spec'):
    PACKAGE_NAME, PACKAGE_DOMAIN, PERMISSIONS = build_config_variable_values(
        ('package.name', PACKAGE_NAME), ('package.domain', PACKAGE_DOMAIN), ('android.permissions', PERMISSIONS))
elif os_platform == 'android':
    _importing_main_name = norm_path(stack_var('__file__') or 'incomplete_main_file' + '.py')
    if os_path_basename(_importing_main_name) in ('__init__' + '.py', '__main__' + '.py'):
        _importing_main_name = os_path_dirname(_importing_main_name)
    _importing_package = os_path_splitext(os_path_basename(_importing_main_name))[0]
    extend_file(f'{_importing_package}_debug.log', f"no {'buildozer.spec'} found/using defaults\n")


if os_platform == 'android':
    # import permissions module from python-for-android (recipes/android/src/android/permissions.py)
    _ap = importlib.import_module('android.permissions')  # from android.permissions ... request_permissions, Permission
    request_permissions, Permission = _ap.request_permissions, _ap.Permission
    autoclass = importlib.import_module('jnius').autoclass     # from jnius import autoclass

    def request_app_permissions(callback: Callable[[list[Any], list[bool]], None] | None = None):
        """ request app/service permissions on Android OS.

        :param callback:        optional callback receiving two list arguments with identical length,
                                the 1st with requested permissions (each of :class:`android.permissions.Permission`) and
                                the 2nd with booleans stating if the permission got granted (`True`)
                                or rejected (`False`).
        """
        permissions = []
        for permission_str in PERMISSIONS.split(','):
            permission = getattr(Permission, permission_str.strip(), None)
            if permission:
                permissions.append(permission)
        request_permissions(permissions, callback=callback)

    def start_app_service(service_arg: str = "") -> Any:
        """ start service.

        :param service_arg:     string to be assigned to environment variable PYTHON_SERVICE_ARGUMENT on service start.
        :return:                service instance.
        """
        service_instance = autoclass(f"{PACKAGE_DOMAIN}.{PACKAGE_NAME}.Service{PACKAGE_NAME.capitalize()}")
        activity = autoclass('org.kivy.android.PythonActivity').mActivity
        service_instance.start(activity, service_arg)        # service_arg will be in env var PYTHON_SERVICE_ARGUMENT

        return service_instance

    request_app_permissions()   # if not yet granted, then request permissions from the app user on (first) app start

else:
    request_app_permissions = dummy_function
    start_app_service = dummy_function


DEBUG_LEVEL_DISABLED: int = 0       #: lowest debug level - only display logging levels ERROR/CRITICAL.
DEBUG_LEVEL_ENABLED: int = 1        #: minimum debugging info - display logging levels WARNING or higher.
DEBUG_LEVEL_VERBOSE: int = 2        #: verbose debug info - display logging levels INFO/DEBUG or higher.
DEBUG_LEVELS: dict[int, str] = {
    DEBUG_LEVEL_DISABLED: 'disabled', DEBUG_LEVEL_ENABLED: 'enabled', DEBUG_LEVEL_VERBOSE: 'verbose'}
""" numeric ids and names of all supported debug levels. """

LOGGING_LEVELS: dict[int, int] = {
    DEBUG_LEVEL_DISABLED: logging.WARNING, DEBUG_LEVEL_ENABLED: logging.INFO, DEBUG_LEVEL_VERBOSE: logging.DEBUG}
""" association between ae debug levels and python logging levels. """

HIDDEN_CREDENTIALS = ('password', 'token')      #: credential keys that are hidden in print/repr output (not if verbose)


def hide_dup_line_prefix(last_line: str, current_line: str) -> str:
    """ replace duplicate characters at the start of two strings with spaces.

    :param last_line:       last line string (e.g., the last line of the text/log file).
    :param current_line:    current line string.
    :return:                current line string but duplicate characters at the beginning are replaced by space chars.
    """
    idx = 0
    min_len = min(len(last_line), len(current_line))
    while idx < min_len and last_line[idx] == current_line[idx]:
        idx += 1
    return " " * idx + current_line[idx:]


MAX_NUM_LOG_FILES: int = 69                         #: maximum number of :ref:`ae log files <ae-log-file>`
LOG_FILE_MAX_SIZE: int = 15                         #: maximum size in MB of rotating :ref:`ae log files <ae-log-file>`
LOG_FILE_IDX_WIDTH: int = len(str(MAX_NUM_LOG_FILES)) + 3
""" width of rotating log file index within log file name; adding +3 to ensure index range up to factor 10^3. """

ori_std_out: TextIO = sys.stdout                    #: original sys.stdout on app startup
ori_std_err: TextIO = sys.stderr                    #: original sys.stderr on app startup

log_file_lock: threading.RLock = threading.RLock()  #: log file rotation multi-threading lock

_LOGGER = None       #: python logger for this module gets lazy/late initialized and only if requested by caller
_MULTI_THREADING_ACTIVATED: bool = False                #: flag if threading is used in your application


def logger_late_init():
    """ check if logging modules got initialized already and if not, then do it now. """
    global _LOGGER                                      # pylint: disable=global-statement
    if not _LOGGER:
        _LOGGER = logging.getLogger(__name__)           # reset (_LOGGER = None) done in unregister_app_instance()


def logger_shutdown():
    """ reset logger and logging module. """
    global _LOGGER                                      # pylint: disable=global-statement
    _LOGGER = None
    logging.shutdown()


def activate_multi_threading():
    """ activate multi-threading for all app instances (normally done at the main app startup). """
    global _MULTI_THREADING_ACTIVATED                   # pylint: disable=global-statement
    _MULTI_THREADING_ACTIVATED = True


def _deactivate_multi_threading():
    """ disable multi threading (needed to reset the app environment in unit testing). """
    global _MULTI_THREADING_ACTIVATED                   # pylint: disable=global-statement
    _MULTI_THREADING_ACTIVATED = False


# pylint: disable=too-many-arguments,too-many-branches,too-many-locals,too-many-statements
def print_out(*objects, sep: str = " ", end: str = '\n', file: TextIO | None = None, flush: bool = False,
              encode_errors_def: str = DEF_ENCODE_ERRORS, logger: logging.Logger | None = None,
              app: AppBase | None = None, **kwargs):
    """ universal/unbreakable print function - replacement for the :func:`built-in python function print() <print>`.

    :param objects:             tuple of objects to be printed. if the first object is a string that starts with a
                                carriage return character (\\\\r), then the print-out will be only sent to the standard
                                output (and will not be added to any active log files - see also
                                :paramref:`.end` argument).
    :param sep:                 separator character between each printed object/string (defaults to a space char).
    :param end:                 finalizing character added to the end of this print-out (defaults to a
                                new-line char/\\\\n). pass a carriage-return char (\\\\r) in order to
                                suppress the print-out into :ref:`ae log file <ae-log-file>` or to any activated python
                                logger - useful for console/shell processing animation (see :meth:`.tcp.TcpServer.run`).
    :param file:                output stream object to be printed to (default=`None` which will use standard output
                                streams). if given, then the redirection to all active log files and python logging
                                loggers will be disabled (even if the :paramref:`.logger` argument is specified).
    :param flush:               flush stream after printing (def=`False`).
    :param encode_errors_def:   default error handling to encode (def=:data:`DEF_ENCODE_ERRORS`).
    :param logger:              used logger to output `objects` (def=`None`). ignored if the :paramref:`.file`
                                argument gets specified/passed.
    :param app:                 the app instance from where this print-out got initiated.
    :param kwargs:              catch unsupported kwargs for debugging (all items will be printed to all the activated
                                logging/output streams).
    """
    processing = end == "\r" or (objects and str(objects[0]).startswith('\r'))  # True if called by Progress.next()
    enc = getattr(file or ori_std_out if processing else sys.stdout, 'encoding', 'utf-8')
    use_py_logger = False

    main_app = main_app_instance()
    if main_app:
        file = main_app.log_file_check(file)    # check if late init of the logging system is needed
    if app and app != main_app:
        file = app.log_file_check(file)         # check sub-app suppress_stdout/log file status and rotation
    else:
        app = main_app

    if processing:
        file = ori_std_out
    elif logger is not None and file is None and (  # pylint: disable=too-many-boolean-expressions
            app and app.py_log_params and main_app != app or main_app and main_app.py_log_params):
        use_py_logger = True
        logger_late_init()

    if kwargs:
        objects += (f"\n   *  EXTRA KWARGS={kwargs}", )

    retries = 2
    while retries:
        try:
            print_strings = tuple(map(lambda _: str(_).encode(enc, errors=encode_errors_def).decode(enc), objects))
            if use_py_logger or _MULTI_THREADING_ACTIVATED:
                print_one_str = sep.join(print_strings)
                sep = ""
                if end and (not use_py_logger or end != '\n'):
                    print_one_str += end
                    end = ""
                print_strings = (print_one_str, )

            if use_py_logger:
                debug_level = app.debug_level if app else DEBUG_LEVEL_VERBOSE
                if logger:      # mypy insists on have this extra check, although `use_py_logger` is including logger
                    logger.log(level=LOGGING_LEVELS[debug_level], msg=print_strings[0])
            else:
                print(*print_strings, sep=sep, end=end, file=file, flush=flush)
            break
        except UnicodeEncodeError:
            fixed_objects = []
            for obj in objects:
                if not isinstance(obj, str) and not isinstance(obj, bytes):
                    obj = str(obj)
                if retries == 2:
                    obj = force_encoding(obj, encoding=enc)
                else:
                    obj = to_ascii(str(obj))
                fixed_objects.append(obj)
            objects = tuple(fixed_objects)
            retries -= 1
        except (IOError, OSError, ValueError, Exception):   # pylint: disable=broad-except
            traceback.print_exc()
            print("...... in ae.core.print_out(", objects, ")")
            break


def debug_out(*objects, **kwargs):
    """ print out if debug mode is enabled. if app instance is available, then use :meth:`AppBase.debug_out` instead.

    :param objects:             see argument description of :meth:`AppBase.debug_out`.
    :param kwargs:              see argument description of :meth:`AppBase.debug_out`.
    """
    getattr(main_app_instance(), 'debug_out', print_out)(*objects, **kwargs)


def verbose_out(*objects, **kwargs):
    """ print out if verbose debug mode is enabled. if app instance is available, then use :meth:`AppBase.verbose_out`.

    :param objects:             see argument description of :meth:`AppBase.verbose_out`.
    :param kwargs:              see argument description of :meth:`AppBase.verbose_out`.
    """
    getattr(main_app_instance(), 'verbose_out', print_out)(*objects, **kwargs)


def is_debug() -> bool:
    """ determine if the debug level of the main app instance is set/enabled.

    :return:                    `True` if the debugging of the main app instance is enabled or if the app main instance
                                did not get registered,
                                else `False` (main app instance exists, but debugging is disabled).
    """
    return getattr(main_app_instance(), 'debug', True)


def is_verbose() -> bool:
    """ determine if the verbose debug level of the main app instance is set/enabled.

    :return:                    `True` if the debugging of the main app instance is enabled or if the app main instance
                                did not get registered, else `False` (main app exists, but no verbose debugging enabled)
    """
    return getattr(main_app_instance(), 'verbose', True)


APP_KEY_SEP: str = '@'      #: separator character used in :attr:`~AppBase.app_key` of :class:`AppBase` instance
_APP_INSTANCES: dict[str, 'AppBase'] = {}  # dict holding references to :class:`AppBase` instances created at run time
_MAIN_APP_INST_KEY: str = ''    #: key in :data:`_APP_INSTANCES` of main :class:`AppBase` instance

app_inst_lock: threading.RLock = threading.RLock()  #: app instantiation multi-threading lock


def main_app_instance() -> AppBase | None:
    """ determine the main instance of the :class:`AppBase` in the current running application.

    :return:                    the main and first-instantiated :class:`AppBase` instance or `None` (if the app is not
                                fully initialized yet).
    """
    with app_inst_lock:
        return _APP_INSTANCES.get(_MAIN_APP_INST_KEY)


def registered_app_names() -> list[str]:
    """ determine the app names of all registered/running applications. """
    with app_inst_lock:
        return [app.app_name for app in _APP_INSTANCES.values()]


def register_app_instance(app: 'AppBase'):
    """ register new :class:`AppBase` instance in :data:`_APP_INSTANCES`.

    :param app:                 :class:`AppBase` instance to register
    """
    with app_inst_lock:
        global _MAIN_APP_INST_KEY                       # pylint: disable=global-statement
        msg = f"register_app_instance({app.app_key}) expects "
        assert app not in _APP_INSTANCES.values(), msg + "new instance - this app got already registered"

        key = app.app_key
        assert key and key not in _APP_INSTANCES, \
            msg + f"non-empty, unique app key (app_name+sys_env_id=={key} keys={list(_APP_INSTANCES.keys())})"

        cnt = len(_APP_INSTANCES)
        if _MAIN_APP_INST_KEY:
            assert cnt > 0, f"No app instances registered but main app key is set to {_MAIN_APP_INST_KEY}"
        else:
            assert cnt == 0, f"{cnt} sub-apps {list(_APP_INSTANCES.keys())} found in registering of main app '{key}'"
            _MAIN_APP_INST_KEY = key
        _APP_INSTANCES[key] = app


def unregister_app_instance(app_key: str) -> AppBase | None:
    """ unregister/remove :class:`AppBase` instance from within :data:`_APP_INSTANCES`.

    :param app_key:             app key of the instance to remove.
    :return:                    removed :class:`AppBase` instance.
    """
    with app_inst_lock:
        logger_shutdown()

        global _MAIN_APP_INST_KEY                       # pylint: disable=global-statement
        app = _APP_INSTANCES.pop(app_key, None)
        cnt = len(_APP_INSTANCES)
        if app_key == _MAIN_APP_INST_KEY:
            _MAIN_APP_INST_KEY = ''
            assert cnt == 0, f"{cnt} sub-apps {list(_APP_INSTANCES.keys())} found on unregister of main app '{app_key}'"
        elif _MAIN_APP_INST_KEY:
            assert cnt > 0, f"Unregistered last app '{app_key}' but was not the main app '{_MAIN_APP_INST_KEY}'"

        return app


def _shut_down_sub_app_instances(timeout: float | None = None):
    """ shut down all sub-thread/sub-app instances.

    :param timeout:             timeout float value in seconds used for the sub-app shutdowns and for the
                                acquisition of the threading locks of :data:`the ae log file <log_file_lock>` and the
                                :data:`app instances <app_inst_lock>`.
    """
    aqc_kwargs: dict[str, Any] = ({'blocking': False} if timeout is None else {'timeout': timeout})
    blocked = app_inst_lock.acquire(**aqc_kwargs)           # pylint: disable=consider-using-with
    try:
        for app in reversed(list(_APP_INSTANCES.values())):  # list() because the weak ref dict gets changed in the loop
            if not app.is_main_app:
                app.shutdown(timeout=timeout)
    finally:
        if blocked:
            app_inst_lock.release()


class _PrintingReplicator:
    """ replacement of standard/error stream replicating print-outs to all active logging streams (log files/buffers).
    """
    def __init__(self, sys_out_obj: TextIO = ori_std_out) -> None:
        """ initialise a new T-stream-object

        :param sys_out_obj:     standard output/error stream to be replicated (def=sys.stdout)
        """
        self.sys_out_obj = sys_out_obj

    def write(self, any_str: str | bytes) -> None:
        """ write string to ae logging and standard output streams.

        :param any_str:         string or bytes to output.
        """
        message = any_str.decode() if isinstance(any_str, bytes) else any_str
        app_streams: list[tuple[AppBase | None, TextIO]] = []
        with log_file_lock, app_inst_lock:
            for app in list(_APP_INSTANCES.values()):
                stream = app.log_file_check(app.active_log_stream)  # check if log rotation or buf-to-file-switch needed
                if stream:
                    app_streams.append((app, stream))
            if not self.sys_out_obj.closed:
                app_streams.append((main_app_instance(), self.sys_out_obj))

            if message and message[0] != '\n' and message[-1] == '\n':
                message = '\n' + message[:-1]
            log_lines = message.split('\n')
            for app_or_none, stream in app_streams:
                line_prefix = '\n' + (app_or_none.log_line_prefix() if app_or_none else '')
                app_msg = line_prefix.join(log_lines)
                try:
                    stream.write(app_msg)
                except UnicodeEncodeError:
                    stream.write(force_encoding(app_msg, encoding=stream.encoding))

    def __getattr__(self, attr: str) -> Any:
        """ get attribute value from the standard output stream.

        :param attr:            name of the attribute to retrieve/return.
        :return:                value of the attribute.
        """
        return getattr(self.sys_out_obj, attr)


_APP_THREADS: weakref.WeakValueDictionary = weakref.WeakValueDictionary()    #: weak references of all app threads


def _register_app_thread():
    """ add a new app thread to _APP_THREADS if not already added. """
    tid = threading.get_ident()
    if tid not in _APP_THREADS:
        _APP_THREADS[tid] = threading.current_thread()


def _join_app_threads(timeout: float | None = None):
    """ join/finish all app threads and finally deactivate multi-threading.

    :param timeout:             timeout float value in seconds for thread joining (def=`None` - block/no-timeout).

    .. note:: this function has to be called by the main app instance only.
    """
    main_thread = threading.current_thread()
    for app_thread in reversed(list(_APP_THREADS.values())):    # threading.enumerate() includes PyCharm/pytest threads
        if app_thread is not main_thread:
            print_out(f"  **  joining thread id <{app_thread.ident or '?id?': >6}> {app_thread.name=}", logger=_LOGGER)
            app_thread.join(timeout)
            if app_thread.ident is not None:     # mypy needs it because ident is optional, but PyCharm is too silly
                _APP_THREADS.pop(app_thread.ident)
    _deactivate_multi_threading()


class AppBase:  # pylint: disable=too-many-instance-attributes
    """ core class providing easy logging and debugging for your application. """
    app_title: str = ""                             #: title/description of this app instance
    app_name: str = ''                              #: name of this app instance
    app_version: str = ''                           #: version of this app instance
    _debug_level: int = DEBUG_LEVEL_VERBOSE         #: debug level of this app instance
    sys_env_id: str = ''                            #: system environment id of this app instance
    suppress_stdout: bool = True                    #: flag to suppress prints to stdout
    startup_end: datetime.datetime | None = None    #: end datetime of the application startup
    _last_log_line_prefix: str = ""                 #: prefix of the last printed log line
    _log_buf_stream: StringIO | None = None         #: log file buffer stream instance
    _log_file_stream: TextIO | None = None          #: log file stream instance
    _log_file_index: int = 0                        #: log file index (for rotating logs)
    _log_file_size_max: float = LOG_FILE_MAX_SIZE   #: maximum log file size in MBytes (rotating log files)
    _log_file_name: str = ""                        #: log file name
    _log_with_timestamp: bool | str = False         #: `True` of strftime format string to enable timestamp
    _nul_std_out: TextIO | None = None              #: logging null stream
    py_log_params: dict[str, Any] = {}              #: dict of config parameters for py logging
    _got_shut_down: bool = False                    #: `True` if this app instance got already shut down

    # pylint: disable=too-many-arguments,too-many-positional-arguments
    def __init__(self, app_title: str = '', app_name: str = '', app_version: str = '', sys_env_id: str = '',
                 debug_level: int = DEBUG_LEVEL_VERBOSE, multi_threading: bool = False, suppress_stdout: bool = False):
        """ initialize a new :class:`AppBase` instance.

        :param app_title:       application title/description setting the attribute :attr:`~ae.core.AppBase.app_title`.
                                if not specified, then the docstring of your app's main module will be used (see
                                :ref:`example <app-title>`).
        :param app_name:        application instance name to set the attribute :attr:`~ae.core.AppBase.app_name`. if not
                                 specified, then the base name of the main module file name will be used.
        :param app_version:     application version string to set the attribute :attr:`~ae.core.AppBase.app_version`. if
                                not specified, then the value of a global variable with the name `__version__` will be
                                used (if declared in the actual call stack).
        :param sys_env_id:      system environment id to set the instance attribute :attr:`~ae.core.AppBase.sys_env_id`.
                                the default value of this argument is an empty string.
        :param debug_level:     default debug level to set the instance attribute :attr:`~ae.core.AppBase.debug_level`.
                                the default value of this argument is :data:`~ae.core.DEBUG_LEVEL_DISABLED`.
        :param multi_threading: pass `True` if this instance will be used in a multi-threading app.
        :param suppress_stdout: pass `True` (for wsgi apps) to prevent any python print outputs to stdout.
        """
        self.startup_beg: datetime.datetime = datetime.datetime.now()   #: begin of app startup datetime
        app_path = sys.argv[0]
        if not os_path_isdir(app_path):                 # if it is a console app module (not a package)
            app_path = os_path_dirname(app_path)        # .. then remove the module file name
        self.app_path: str = norm_path(app_path)        #: path to the folder of your main app code file

        if not app_title:
            doc_str = (stack_var('__doc__') or "").strip()
            app_title = doc_str.splitlines()[0] if doc_str else ""
        self.app_title: str = app_title                                         #: title of this app instance
        self.app_name: str = app_name or app_name_guess()                       #: name of this app instance
        self.app_version: str = app_version or stack_var('__version__') or ""   #: version of this app instance
        self._debug_level: int = debug_level                                    #: debug level of this app instance
        self.sys_env_id: str = sys_env_id                                       #: system environment id of this app

        if multi_threading:
            activate_multi_threading()

        self.suppress_stdout: bool = suppress_stdout                            #: flag to suppress prints to stdout
        self.startup_end: datetime.datetime | None = None                       #: end datetime of the app startup

        _register_app_thread()
        register_app_instance(self)

        if self.is_main_app:                            # if main/first app instance then init PATH_PLACEHOLDERS
            self._init_path_placeholders()              # and check/correct them on restricted file system write access

            app_path, cwd_path = norm_path(app_path), norm_path(os.getcwd())
            if app_path == cwd_path:                    # if this app is not a dev-tool/pjm
                destination_files = check_all()         # then prepare the app on first-run after install/ubgrade
                self.vpo(f"AppBase.__init__() updated {len(destination_files)} {destination_files=}")
            else:
                self.vpo(f"AppBase.__init__() upgrade check skipped because {app_path=} != {cwd_path=}")

    def _init_path_placeholders(self):
        """ extend and correct path placeholders and ensure write access for some of them. """
        # correct app name guess, init by :mod:`ae.paths` (main app from ("", 'pyTstConsAppKey', '_jb_pytest_runner'))
        PATH_PLACEHOLDERS['main_app_name'] = PATH_PLACEHOLDERS['app_name'] = self.app_name
        PATH_PLACEHOLDERS['app'] = app_data_path()
        PATH_PLACEHOLDERS['ado'] = app_docs_path()

        add_common_storage_paths()  # determine platform-specific path placeholders, like e.g. {pictures}, {documents}..

        # to unmask in :meth:`ae.core.AppBase.__init__`/:meth:`ae.updater.check_all` the masked .apk extension of the
        # APK, embedded via pjm-build_gui_app action, because buildozer/p4a does not embed it having an .apk extension
        if os_platform == 'android':  # only needed for APKs on Android OS; not needed for AAR app packages
            PATH_PLACEHOLDERS['apk_ext'] = 'apk'

        self._path_placeholders_corrections()

    def _path_placeholders_corrections(self):
        """ check folder/file write access for placeholders {ado}, {doc}, {documents}, and {downloads}

        correct/redirect paths to subfolders of {videos}, {pictures}, {usr}, especially if os_platform=='android'
        version > 12 / API-level > 33 (adding the Android app permission MANAGE_EXTERNAL_STORAGE did not help).
        """
        file_content = "check right file content"
        for placeholder in [_ for _ in ('ado', 'doc', 'documents', 'downloads') if _ in PATH_PLACEHOLDERS]:
            name = f'check_write_access_on_{placeholder}'
            cph_path = normalize('{' + placeholder + '}')
            cph_exists = os_path_isdir(cph_path)
            chk_path = os_path_join(cph_path, f"{name}_dir")
            chk_suffix = defuse("svc://chk_usr:chk_pw@chk_host/chk_path")
            chk_file = os_path_join(chk_path, f"{name}_file_{chk_suffix}")
            err_msg = f"{chk_path=}"
            access = False
            try:
                write_file(chk_file, file_content, make_dirs=True)
                assert os_path_isfile(chk_file)
                access = read_file(chk_file) == file_content
                assert access
            except (AssertionError, PermissionError, Exception) as chk_ex:  # pylint: disable=broad-except
                err_msg += f": {chk_ex=!r}"
                for alternative in [_ for _ in ('documents', 'videos', 'pictures', 'usr')
                                    if _ != placeholder and _ in PATH_PLACEHOLDERS]:
                    aph_path = normalize('{' + alternative + '}')
                    aph_exists = os_path_isdir(aph_path)
                    alt_path = os_path_join(aph_path, self.app_name + "_" + placeholder)
                    alt_file = os_path_join(alt_path, f"{name}_file_{chk_suffix}")
                    try:
                        write_file(alt_file, file_content, make_dirs=True)
                        assert os_path_isfile(alt_file)
                        access = read_file(alt_file) == file_content
                        assert access
                    except (AssertionError, PermissionError, Exception) as alt_ex:  # pylint: disable=broad-except
                        err_msg += f"; {alternative=} access error {alt_ex=} for {alt_file=}"
                    finally:
                        if access and os_path_isfile(alt_file):
                            os.remove(alt_file)         # leave just created alt_path folder in place
                        else:
                            shutil.rmtree(alt_path if aph_exists else aph_path, ignore_errors=True)
                    if access:
                        PATH_PLACEHOLDERS[placeholder] = alt_path
                        self.vpo(f"redirected path {placeholder=} from write protected {chk_path=} to {alt_path=}")
                        break
            finally:
                shutil.rmtree(chk_path if cph_exists else cph_path, ignore_errors=True)
            if not access:
                self.po(f"AppBase._init_path_placeholder ignored {placeholder=} errors: {err_msg}")

    @property
    def active_log_stream(self) -> StringIO | TextIO | None:
        """ check if ae logging is active and if yes, then return the currently used log stream (read-only property).

        :return:                log file or buf stream if logging is activated, else `None`.
        """
        with log_file_lock:
            return self._log_file_stream or self._log_buf_stream

    @property
    def app_key(self) -> str:
        """ determine the key of this application class instance (read-only property).

        :return:                application key string.
        """
        return self.app_name + APP_KEY_SEP + self.sys_env_id

    @property
    def debug_level(self) -> int:
        """ debug level property:

        :getter:                return the current debug level of this app instance.
        :setter:                change the debug level of this app instance.
        """
        return self._debug_level

    @debug_level.setter
    def debug_level(self, debug_level: int):
        """ debug level setter (added for easier overwrite in inheriting classes). """
        self._debug_level = debug_level

    @property
    def debug(self) -> bool:
        """ `True` if the app is in debug mode. """
        return self._debug_level >= DEBUG_LEVEL_ENABLED

    @property
    def is_main_app(self) -> bool:
        """ returns `True` if this app instance is the main/first one or if there is already no main app instance. """
        return main_app_instance() in (None, self)

    @property
    def verbose(self) -> bool:
        """ `True` if the app is in verbose debug mode. """
        return self._debug_level >= DEBUG_LEVEL_VERBOSE

    def call_method(self, callback: Callable | str, *args, **kwargs) -> Any:
        """ call passed callable/method with the passed args, catching and logging exceptions preventing app exit.

        :param callback:            either a callable or the name of the main app method of this instance to call.
        :param args:                args passed to the main app method to be called.
        :param kwargs:              kwargs passed to the main app method to be called.
        :return:                    the return value of the called method
                                    or `None` if the callback method throws exception/does not exist.
        """
        if isinstance(callback, str):
            callback = getattr(self, callback, None)    # type: ignore
            if callback is None:
                return None

        try:
            return callback(*args, **kwargs)            # type: ignore
        except (AttributeError, LookupError, TypeError, ValueError, Exception) as ex:  # pylint: disable=broad-except
            self.po(f" ***  AppBase.call_method({callback}, {args}, {kwargs}): {ex}\n{traceback.format_exc()}")

        return None

    def init_logging(self, py_logging_params: dict[str, Any] | None = None, log_file_name: str = "",
                     log_file_size_max: float = LOG_FILE_MAX_SIZE, log_with_timestamp: bool | str = False,
                     disable_buffering: bool = False):
        """ initialize the logging system.

        :param py_logging_params:   config dict for python logging configuration. if this dict is not empty, then python
                                    logging is configured with the given options in this dict and all the other kwargs
                                    are ignored.
        :param log_file_name:       default log file name for ae logging (def='' - ae logging disabled).
        :param log_file_size_max:   max. size in MB of ae log file (def=LOG_FILE_MAX_SIZE).
        :param log_with_timestamp:  add a timestamp prefix to each log line if `True` or a non-empty strftime compatible
                                    format string.
        :param disable_buffering:   pass `True` to disable ae log buffering at app startup.
        """
        with log_file_lock:
            if py_logging_params:                   # init python logging - app is using python logging module
                logger_late_init()
                # logging.basicConfig(level=logging.DEBUG, style='{')
                logging.config.dictConfig(py_logging_params)     # re-configure py logging module
                self.py_log_params = py_logging_params
            else:                                   # (re-)init ae logging
                if self._log_file_stream:
                    self._close_log_file()
                    self._std_out_err_redirection(False)
                self._log_file_name = log_file_name
                self._log_file_size_max = log_file_size_max
                self._log_with_timestamp = log_with_timestamp
                if not disable_buffering:
                    self._log_buf_stream = StringIO(initial_value="\n  vv  Log Buffer\n" if self.debug else "")

    def log_line_prefix(self) -> str:
        """ compile prefix of log print-out line for this :class:`AppBase` instance.

        :return:                log file line prefix string including one space as a separator character at the end.
        """
        parts = []
        if _MULTI_THREADING_ACTIVATED:
            parts.append(f"<{threading.get_ident(): >6}>")
        if self.app_key[-1] != APP_KEY_SEP:
            parts.append(f"{{{self.app_key: <6}}}")
        if self._log_with_timestamp:
            format_string = DATE_TIME_ISO if isinstance(self._log_with_timestamp, bool) else self._log_with_timestamp
            parts.append(datetime.datetime.now().strftime(format_string))
        if self.debug:
            parts.append(f"[{DEBUG_LEVELS[self.debug_level][0]}]")

        prefix = "".join(parts)
        with log_file_lock:
            last_pre = self._last_log_line_prefix
            self._last_log_line_prefix = prefix

        return hide_dup_line_prefix(last_pre, prefix) + " "

    def log_file_check(self, curr_stream: TextIO | None = None) -> TextIO | None:
        """ check and possibly correct log file status and the passed currently used stream.

        :param curr_stream:     currently used stream.
        :return:                stream passed into :paramref:`~log_file_check.curr_stream` or
                                new/redirected stream of :paramref:`~log_file_check.curr_stream` or
                                `None` if :paramref:`~log_file_check.curr_stream` is `None`.
        """
        old_stream = new_stream = None
        with log_file_lock:
            if old_stream := self._log_file_stream:
                old_stream.seek(0, 2)  # seek EOF due to the non-posix-compliant Windows feature
                if old_stream.tell() >= self._log_file_size_max * 1024 * 1024:
                    self._close_log_file()
                    self._rename_log_file()
                    self._open_log_file()
                    new_stream = self._log_file_stream
            elif self._log_file_name:
                old_stream = self._log_buf_stream
                self._open_log_file()
                self._std_out_err_redirection(True)
                self._flush_and_close_log_buf()
                new_stream = self._log_file_stream
            elif self.suppress_stdout and not self._nul_std_out:    # _std_out_err_redirection does it
                old_stream = sys.stdout
                # pylint: disable-next=unspecified-encoding, consider-using-with
                sys.stdout = self._nul_std_out = new_stream = open(os.devnull, 'w')

        if curr_stream == old_stream and new_stream:
            return new_stream
        return curr_stream

    def print_out(self, *objects, file: TextIO | None = None, **kwargs):
        """ app-instance-specific print-outs (has an alias named :meth:`.po`).

        :param objects:         objects to be printed out.
        :param file:            output stream object to be printed to (def=`None`). passing `None` on a main app
                                instance will print the objects to the standard output and any active log files. on
                                the contrary, on a sub-app/sub-thread instance with an active log file, the print-out
                                will get redirected exclusively/only to the log file of this sub-app instance.
        :param kwargs:          all the other supported kwargs of this method are documented
                                :func:`at the print_out() function of this module <print_out>`.
        """
        if file is None and main_app_instance() is not self:  # self.is_main_app==True when main_app_instance() is None
            with log_file_lock:
                file = self._log_buf_stream or self._log_file_stream
        if file:
            kwargs['file'] = file
        if 'app' not in kwargs:
            kwargs['app'] = self
        print_out(*objects, **kwargs)

    po = print_out          #: alias of method :meth:`.print_out`

    def debug_out(self, *objects, **kwargs):
        """ print objects if the debug level of this app instance is enabled (has an alias named :meth:`.dpo`).

        :param objects:             objects to be printed out.
        :param kwargs:              all the supported kwargs of this method are documented at the
                                    :func:`print_out() function <core.print_out>`.
        """
        if self.debug_level >= DEBUG_LEVEL_ENABLED:
            self.po(*objects, **kwargs)

    dpo = debug_out         #: alias of method :meth:`.debug_out`

    def verbose_out(self, *objects, **kwargs):
        """ print objects only on verbose debug level (has an alias named :meth:`.vpo`).

        :param objects:         objects to be printed out.
        :param kwargs:          the :paramref:`~.core.AppBase.print_out.file` argument is documented at the
                                :meth:`~.core.AppBase.print_out` method of the :class:`~.core.AppBase` class. all other
                                supported kwargs of this method are documented at the
                                :func:`print_out() function <~ae.core.print_out>` of the :mod:`~.core` module.
        """
        if self.debug_level >= DEBUG_LEVEL_VERBOSE:
            self.po(*objects, **kwargs)

    vpo = verbose_out         #: alias of method :meth:`.verbose_out`

    def shutdown(self, exit_code: int | None = 0, error_message: str = "", timeout: float | None = None):
        """ shutdown this app instance, and if it is the main app instance, then also any created sub-app-instances.

        :param exit_code:       set application OS exit code - ignored if this is NOT the main app instance (def=0).
                                pass `None` to prevent call of sys.exit(exit_code).
        :param error_message:   optional shutdown error message.
        :param timeout:         optional timeout float value in seconds used for the thread termination/joining, for the
                                shutdowns of the app/sub-app instances and for the acquisition of the threading locks of
                                :data:`the ae log file <log_file_lock>` and the :data:`app instances <app_inst_lock>`.
        """
        is_main_app_instance = main_app_instance() is self  # self.is_main_app==True when main_app_instance() is None
        force = is_main_app_instance and exit_code          # prevent deadlock on app error exit/shutdown

        if error_message:
            self.po("***** " + error_message)
        if exit_code is not None:
            if not 0 <= exit_code <= 255:
                self.po(f"  ### extended exit code {exit_code}! most shells only get 8 bits(0..255)=={exit_code % 256}")
            self.po(f"##### {'forced ' if force else ''}shutdown of {self.app_name} with {exit_code=}", logger=_LOGGER)

        if self._got_shut_down:
            return  # needed for unit test runs where sys.exit() got patched or caught via pytest.raises(SystemExit)
        self._got_shut_down = True

        aqc_kwargs: dict[str, Any] = {'blocking': False} if timeout is None else {'timeout': timeout}

        app_lock = (False if force else app_inst_lock.acquire(**aqc_kwargs))    # pylint: disable=consider-using-with

        if is_main_app_instance:
            _shut_down_sub_app_instances(timeout=timeout)
            if _MULTI_THREADING_ACTIVATED:
                _join_app_threads(timeout=timeout)

        log_lock = (False if force else log_file_lock.acquire(**aqc_kwargs))    # pylint: disable=consider-using-with

        self._flush_and_close_log_buf()
        self._close_log_file()
        if self._log_file_index:
            self._rename_log_file()

        if self._nul_std_out:
            if not self._nul_std_out.closed:
                self._append_eof_and_flush_file(self._nul_std_out, "NUL stdout")
                self._nul_std_out.close()
            self._nul_std_out = None

        if self.py_log_params:
            logging.shutdown()

        self._std_out_err_redirection(False)

        if log_lock:
            log_file_lock.release()

        unregister_app_instance(self.app_key)

        if app_lock:
            app_inst_lock.release()

        if is_main_app_instance:
            if not self.verbose:  # if not in verbose debug mode then cleanup all the created temporary folder contexts
                for context in list(_temp_folders):
                    temp_context_cleanup(context)

            if exit_code is not None:
                sys.exit(exit_code)

    def _std_out_err_redirection(self, redirect: bool):
        """ enable/disable the redirection of the standard output/error TextIO streams if needed.

        :param redirect:        pass `True` to enable or `False` to disable the redirection.
        """
        is_main_app_instance = main_app_instance() is self          # is_main_app==True when main_app_instance() is None
        if redirect:
            if not isinstance(sys.stdout, _PrintingReplicator):     # sys.stdout==ori_std_out fails on pytest/capsys
                if not self.suppress_stdout:
                    std_out = ori_std_out
                elif self._nul_std_out and not self._nul_std_out.closed:
                    std_out = self._nul_std_out
                else:
                    # pylint: disable-next=unspecified-encoding, consider-using-with
                    std_out = self._nul_std_out = open(os.devnull, 'w')
                sys.stdout = cast(TextIO, _PrintingReplicator(sys_out_obj=std_out))
                sys.stderr = cast(TextIO, _PrintingReplicator(sys_out_obj=ori_std_err))
        else:
            if is_main_app_instance:
                sys.stderr = ori_std_err
                sys.stdout = ori_std_out

        if is_main_app_instance:
            if redirect:
                faulthandler.enable(file=sys.stdout.fileno())
            elif faulthandler.is_enabled():
                faulthandler.disable()

    def _append_eof_and_flush_file(self, stream_file: TextIO, stream_name: str):
        """ add a special end-of-file marker in debug mode and flush the internal buffers to the file stream.

        :param stream_file:     file stream.
        :param stream_name:     name of the file stream (only used for debugging/error messages).
        """
        try:
            try:
                print(file=stream_file)  # cannot use print_out() here because of recursions on log file rotation
                if self.debug:
                    print('EoF', file=stream_file)
            except Exception as ex:     # pylint: disable=broad-except
                self.po(f"Ignorable {stream_name} end-of-file marker exception={ex}", logger=_LOGGER)

            stream_file.flush()

        except Exception as ex:         # pylint: disable=broad-except
            self.po(f"Ignorable {stream_name} flush exception={ex}", logger=_LOGGER)

    def _flush_and_close_log_buf(self):
        """ flush and close ae log buffer and pass content to the log stream if opened. """
        stream = self._log_buf_stream
        if stream:
            if self._log_file_stream:
                self._append_eof_and_flush_file(stream, "ae log buf")
                buf = stream.getvalue() + ("\n  ^^  End Of Log Buffer" if self.debug else "")
                self._log_file_stream.write(buf)
            self._log_buf_stream = None
            stream.close()

    def _open_log_file(self):
        """ open the ae log file with a path and file name specified by :attr:`_log_file_name`. """
        log_dir = os_path_dirname(self._log_file_name)
        if log_dir and not os_path_isdir(log_dir):
            os.mkdir(log_dir)
        # pylint: disable-next=unspecified-encoding, consider-using-with
        self._log_file_stream = open(self._log_file_name, "w", errors=DEF_ENCODE_ERRORS)

    def _close_log_file(self):
        """ close the ae log file. """
        if stream := self._log_file_stream:
            self._append_eof_and_flush_file(stream, "ae log file")
            self._log_file_stream = None
            stream.close()

    def _rename_log_file(self):
        """ rename rotating log file, keeping first/startup log and log file count below :data:`MAX_NUM_LOG_FILES`. """
        file_base, file_ext = os_path_splitext(self._log_file_name)
        dfn = f"{file_base}-{self._log_file_index:0>{LOG_FILE_IDX_WIDTH}}{file_ext}"
        if os_path_isfile(dfn):
            os.remove(dfn)                              # remove the old log file from the previous app run
        if os_path_isfile(self._log_file_name):         # prevent errors after log file error or unit test cleanup
            os.rename(self._log_file_name, dfn)

        self._log_file_index += 1
        if self._log_file_index > MAX_NUM_LOG_FILES:    # use > instead of >= to always keep the first/startup log file
            first_idx = self._log_file_index - MAX_NUM_LOG_FILES
            dfn = f"{file_base}-{first_idx:0>{LOG_FILE_IDX_WIDTH}}{file_ext}"
            if os_path_isfile(dfn):
                os.remove(dfn)


TempContextType = str                                   #: id/key of a temporary directory context
_temp_folders: dict[TempContextType, tuple[tempfile.TemporaryDirectory, list[str]]] = {}  #: temporary folders


def temp_context_cleanup(context: TempContextType = ""):
    """ clean up temporary folders and files.

    :param context:             temporary directory context name. if not specified or passed as an empty string then
                                the default context will be cleaned up.
    """
    if ctx := _temp_folders.pop(context, None):
        ctx[0].cleanup()


def temp_context_folders(context: TempContextType = "") -> list[str]:
    """ determine the folders created under the specified temporary directory context.

    :param context:             temporary directory context name. if not specified or passed as an empty string then
                                the default context will be cleaned up.
    :return:                    list of folders created underneath the temporary directory of the specified context.
                                or an empty list if the context does not exist (or got cleaned up).
    """
    if context in _temp_folders:
        return _temp_folders[context][1]
    return []


def temp_context_get_or_create(context: TempContextType = "", folder_name: str = "") -> str:
    """ get or create (if not exists) a temporary directory context with optional sub-folder.

    :param context:             temporary folder context name. if not specified or passed as an empty string then
                                the default context will be used/created
    :param folder_name:         optional name of a sub-folder.
    :return:                    absolute path of the temporary directory (including the optional sub-folder).
    """
    if context in _temp_folders:
        temp_obj, folders = _temp_folders[context]
    else:
        temp_obj = tempfile.TemporaryDirectory()    # pylint: disable=consider-using-with
        folders = []
        _temp_folders[context] = (temp_obj, folders)

    folder_path = norm_path(os_path_join(temp_obj.name, folder_name))

    if folder_name not in folders:
        if folder_name:
            os.makedirs(folder_path, exist_ok=True)
        folders.append(folder_name)

    return folder_path
