# Python API reference

The whole surface is the {class}`~crowdsky_client.Client` class plus the
{class}`~crowdsky_client.CrowdSkyError` exception. These names are stable — CrowdSci modules and the
Zeus runner code against them.

```python
from crowdsky_client import Client, CrowdSkyError
```

## `Client`

```{eval-rst}
.. autoclass:: crowdsky_client.Client
   :members:
   :member-order: bysource
```

## `UploadReport`

Returned by {meth}`~crowdsky_client.Client.upload_raw_frames`.

```{eval-rst}
.. autoclass:: crowdsky_client.UploadReport
   :members:
   :member-order: bysource
```

## Exceptions

```{eval-rst}
.. autoexception:: crowdsky_client.CrowdSkyError
   :members:
```

## Chunk grouping

Mostly internal to {meth}`~crowdsky_client.Client.upload_raw_frames`, but exposed so you can
inspect what an upload *would* do before running it.

```{eval-rst}
.. automodule:: crowdsky_client.chunks
   :members: ChunkGroup, chunk_key_for, telescope_id_for, group_frames, read_frame_header
   :member-order: bysource
```

## Module constants

```{eval-rst}
.. autodata:: crowdsky_client.HEALPIX_NSIDE
.. autodata:: crowdsky_client.HEALPIX_ORDER
.. autodata:: crowdsky_client.MAX_FILE_BYTES
.. autodata:: crowdsky_client.MAX_UPLOAD_FILES
.. autodata:: crowdsky_client.MAX_UPLOAD_TOTAL_MB
.. autodata:: crowdsky_client.RAW_EXTENSIONS
```

`CrowdSkyClient` is kept as an alias of `Client` for backward compatibility with earlier
CrowdSci-side code.
