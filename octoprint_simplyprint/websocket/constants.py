# SimplyPrint
# Copyright (C) 2020-2022  SimplyPrint ApS
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.
#

SP_BACKEND_VERSION = "0.1"
WS_TEST_ENDPOINT = f"wss://testws2.simplyprint.io/{SP_BACKEND_VERSION}/p"
WS_PROD_ENDPOINT = f"wss://ws.simplyprint.io/{SP_BACKEND_VERSION}/p"

# Development/testing only: replaces both endpoints above, e.g.
# SIMPLYPRINT_WS_ENDPOINT=ws://127.0.0.1:8765/0.1/p. Read from the
# environment of the OctoPrint process, never from settings.
WS_ENDPOINT_OVERRIDE_ENV = "SIMPLYPRINT_WS_ENDPOINT"

PLUGIN_INSTALL_URL = "https://github.com/SimplyPrint/OctoPrint-SimplyPrint/archive/master.zip"
TEST_PLUGIN_INSTALL_URL = "https://github.com/Arksine/OctoPrint-SimplyPrint/dev-sp-websocket-20220414/master.zip"

LOGS_TEST_UPLOAD_URL = "https://apirewrite.simplyprint.io/printers/ReceiveLogs?pid="
LOGS_PROD_UPLOAD_URL = "https://api.simplyprint.io/printers/ReceiveLogs?pid="
