
import unittest.mock

import pytest

from test.unit.terrareg import TerraregUnitTest
from test import client, app_context, test_request_context


class TestPrometheusMetrics(TerraregUnitTest):
    """Test global usage stats endpoint"""

    def test_prometheus_metrics(
            self, app_context,
            test_request_context,
            client
        ):
        """Test update of repository URL."""
        with client, \
                unittest.mock.patch('terrareg.analytics.AnalyticsEngine.get_prometheus_metrics') as mock_get_prometheus_metrics:

            mock_get_prometheus_metrics.return_value = """
# HELP unittest_output_count Unittest test output
# # TYPE unittest_output_count counter
# unittest_output_count 5
""".strip()

            res = client.get('/metrics')

            assert res.data.decode('utf-8') == """
# HELP unittest_output_count Unittest test output
# # TYPE unittest_output_count counter
# unittest_output_count 5
""".strip()
            assert res.status_code == 200
            assert res.headers['Content-Type'] == 'text/plain; version=0.0.4'

            mock_get_prometheus_metrics.assert_called_once()

    def test_prometheus_metrics_enabled_when_unauthenticated_access_enabled(
            self, app_context,
            test_request_context,
            client
        ):
        """Test metrics endpoint is served when unauthenticated access is allowed (default)."""
        with client, \
                unittest.mock.patch('terrareg.config.Config.ALLOW_UNAUTHENTICATED_ACCESS', True), \
                unittest.mock.patch('terrareg.analytics.AnalyticsEngine.get_prometheus_metrics') as mock_get_prometheus_metrics:

            mock_get_prometheus_metrics.return_value = 'unittest_metrics'

            res = client.get('/metrics')

            assert res.status_code == 200
            mock_get_prometheus_metrics.assert_called_once()

    def test_prometheus_metrics_disabled_by_default_when_unauthenticated_access_disabled(
            self, app_context,
            test_request_context,
            client
        ):
        """Test metrics endpoint is disabled by default when unauthenticated access is disabled."""
        with client, \
                unittest.mock.patch('terrareg.config.Config.ALLOW_UNAUTHENTICATED_ACCESS', False), \
                unittest.mock.patch('terrareg.analytics.AnalyticsEngine.get_prometheus_metrics') as mock_get_prometheus_metrics:

            res = client.get('/metrics')

            assert res.status_code == 404
            mock_get_prometheus_metrics.assert_not_called()

    @pytest.mark.parametrize('allow_unauthenticated_access', [True, False])
    def test_prometheus_metrics_hard_disabled_override(
            self, allow_unauthenticated_access, app_context,
            test_request_context,
            client
        ):
        """Test metrics endpoint is disabled when hard disabled, regardless of unauthenticated access setting."""
        with client, \
                unittest.mock.patch('terrareg.config.Config.ALLOW_UNAUTHENTICATED_ACCESS', allow_unauthenticated_access), \
                unittest.mock.patch('terrareg.config.Config.ENABLE_PROMETHEUS_METRICS', False), \
                unittest.mock.patch('terrareg.analytics.AnalyticsEngine.get_prometheus_metrics') as mock_get_prometheus_metrics:

            res = client.get('/metrics')

            assert res.status_code == 404
            mock_get_prometheus_metrics.assert_not_called()

    def test_prometheus_metrics_hard_enabled_override(
            self, app_context,
            test_request_context,
            client
        ):
        """Test metrics endpoint is enabled when hard enabled, even when unauthenticated access is disabled."""
        with client, \
                unittest.mock.patch('terrareg.config.Config.ALLOW_UNAUTHENTICATED_ACCESS', False), \
                unittest.mock.patch('terrareg.config.Config.ENABLE_PROMETHEUS_METRICS', True), \
                unittest.mock.patch('terrareg.analytics.AnalyticsEngine.get_prometheus_metrics') as mock_get_prometheus_metrics:

            mock_get_prometheus_metrics.return_value = 'unittest_metrics'

            res = client.get('/metrics')

            assert res.status_code == 200
            mock_get_prometheus_metrics.assert_called_once()
