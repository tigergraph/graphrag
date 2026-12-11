# Copyright (c) 2024-2026 TigerGraph, Inc.
#
# This program may be redistributed and/or modified under the terms of the GNU
# Affero General Public License as published by the Free Software Foundation,
# either version 3 of the License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful, but WITHOUT
# ANY WARRANTY; without even the implied warranty of MERCHANTABILITY or FITNESS
# FOR A PARTICULAR PURPOSE. See the GNU Affero General Public License for more
# details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program. If not, see <https://www.gnu.org/licenses/>.

"""Parse TigerGraph responses with jiter instead of orjson.

pyTigerGraph parses every response with orjson whenever orjson is installed,
and other dependencies install it. orjson has known vulnerabilities with no
fixed release. jiter parses almost as fast; a response it rejects (for
example one nested deeper than it allows) is parsed by the standard json
module, so every response that parsed before still parses.
"""

import json
import logging

logger = logging.getLogger(__name__)


class _JiterBackend:
    """Stands in for the orjson module where pyTigerGraph calls ``loads``."""

    @staticmethod
    def loads(data):
        import jiter

        raw = data.encode("utf-8") if isinstance(data, str) else data
        try:
            # No string cache: values are never looked up by hash.
            return jiter.from_json(raw, cache_mode=False)
        except ValueError:
            return json.loads(data)


def use_jiter_for_tigergraph() -> bool:
    """Make pyTigerGraph parse responses with jiter. Returns whether it applied."""
    # TODO(GML-2573): remove when pyTigerGraph no longer uses orjson.
    try:
        import jiter  # noqa: F401
        import pyTigerGraph.common.base as tg_base
    except ImportError as e:
        logger.warning(f"TigerGraph responses keep the default JSON parser: {e}")
        return False
    if not hasattr(tg_base, "_HAS_ORJSON") or not hasattr(tg_base, "_orjson"):
        logger.warning(
            "TigerGraph responses keep the default JSON parser: "
            "this pyTigerGraph version has no JSON backend hook"
        )
        return False
    tg_base._orjson = _JiterBackend
    tg_base._HAS_ORJSON = True
    return True
