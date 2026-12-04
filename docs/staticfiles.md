
Starlette also includes a `StaticFiles` class for serving files in a given directory:

### StaticFiles

Signature: `StaticFiles(directory=None, packages=None, html=False, check_dir=True, follow_symlink=False, consistent_file=False)`

* `directory` - A string or [os.PathLike][pathlike] denoting a directory path.
* `packages` - A list of strings or list of tuples of strings of python packages.
* `html` - Run in HTML mode. Automatically loads `index.html` for directories if such file exist.
* `check_dir` - Ensure that the directory exists upon instantiation. Defaults to `True`.
* `follow_symlink` - A boolean indicating if symbolic links for files and directories should be followed. Defaults to `False`.
* `consistent_file` - A boolean indicating that each request should select and pin exactly one file version (by opening the file and `fstat`-ing the open descriptor) before evaluating conditional headers or byte ranges. Use it when files are published through atomic path replacement. Defaults to `False`, preserving the historical stat-then-open behavior.

You can combine this ASGI application with Starlette's routing to provide
comprehensive static file serving.

```python
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.staticfiles import StaticFiles


routes = [
    ...
    Mount('/static', app=StaticFiles(directory='static'), name="static"),
]

app = Starlette(routes=routes)
```

Static files will respond with "404 Not found" or "405 Method not allowed"
responses for requests which do not match. In HTML mode if `404.html` file
exists it will be shown as 404 response.

#### Consistent file versions for atomic deployments

If you publish new static artifacts by writing them to a temporary path and
atomically replacing the served path (for example with `os.replace`), enable
`consistent_file=True` so that one request never mixes metadata from the old
release with content from the new one. Each request opens the selected file
once and derives `ETag`, `Last-Modified`, `Content-Length` and range metadata
from that pinned version; `If-None-Match` and `If-Modified-Since` checks (and
the `Range` / `If-Range` handling of the underlying `FileResponse`) therefore
always refer to the version actually served. The guarantee applies to plain
files, to HTML-mode `index.html` and to `404.html`, while the existing routing
and redirect behavior is unchanged. A file that vanishes before selection
produces the usual `404` response.

```python
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.staticfiles import StaticFiles

routes = [
    Mount("/static", app=StaticFiles(directory="static", html=True, consistent_file=True), name="static"),
]

app = Starlette(routes=routes)
```

With `consistent_file=False` (the default), `StaticFiles` keeps the original
behavior of stat-ing the path during lookup and opening it when the response
is streamed.

The `packages` option can be used to include "static" directories contained within
a python package. The Python "bootstrap4" package is an example of this.

```python
from starlette.applications import Starlette
from starlette.routing import Mount
from starlette.staticfiles import StaticFiles


routes=[
    ...
    Mount('/static', app=StaticFiles(directory='static', packages=['bootstrap4']), name="static"),
]

app = Starlette(routes=routes)
```

By default `StaticFiles` will look for `statics` directory in each package,
you can change the default directory by specifying a tuple of strings.

```python
routes=[
    ...
    Mount('/static', app=StaticFiles(packages=[('bootstrap4', 'static')]), name="static"),
]
```

You may prefer to include static files directly inside the "static" directory
rather than using Python packaging to include static files, but it can be useful
for bundling up reusable components.

[pathlike]: https://docs.python.org/3/library/os.html#os.PathLike
