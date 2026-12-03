"""Exercise the real task bodies without installing/running an Airflow scheduler."""
import ast
import logging
import os
import signal
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from dags.study_sources import DEFAULT_BUCKET, parse_study_source, target_buckets


class TaskTests(unittest.TestCase):
    def test_diagnostic_image_and_import_only_tracing(self):
        source = Path(__file__).resolve().parents[1] / 'dags/containerized_workers.py'
        wanted = {'K8S_IMAGE_VALIDATE', '_POD_OVERRIDE_VALIDATE', '_POD_OVERRIDE_IMPORT'}
        nodes = [node for node in ast.parse(source.read_text()).body
                 if (isinstance(node, ast.FunctionDef) and node.name == '_make_cbioportal_pod_override')
                 or (isinstance(node, ast.Assign) and any(
                     isinstance(target, ast.Name) and target.id in wanted for target in node.targets))]
        env = dict(k8s=SimpleNamespace(V1EnvVar=SimpleNamespace,
                                      V1ResourceRequirements=SimpleNamespace),
                   _SAML2AWS_ENV=SimpleNamespace(name='SAML2AWS_SKIP', value='true'),
                   _pod_override=lambda **kwargs: kwargs)
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), 'exec'), env)
        for name in ('_POD_OVERRIDE_VALIDATE', '_POD_OVERRIDE_IMPORT'):
            self.assertEqual(env[name]['image'], 'ghcr.io/cbioportal/containerized-importer-core@sha256:c7677619303911d726fa900c5210ba01819d5f9d0c73c6691f22ad4b61fa145d')
        validation_env = {v.name: v.value for v in env['_POD_OVERRIDE_VALIDATE']['env']}
        import_env = {v.name: v.value for v in env['_POD_OVERRIDE_IMPORT']['env']}
        self.assertNotIn('JAVA_TOOL_OPTIONS', validation_env)
        self.assertEqual(import_env['JAVA_TOOL_OPTIONS'], '-Dcbio.jdbc.diagnostics=true')
        self.assertEqual(import_env['JAVA_OPTS'], '-Xmx22g')
        self.assertEqual(env['_POD_OVERRIDE_IMPORT']['resources'].limits, {'memory': '26Gi'})

    def setUp(self):
        source = Path(__file__).resolve().parents[1] / 'dags/import_containerized_dag.py'
        tree = ast.parse(source.read_text())
        nodes = []
        wanted = {'_validate_skips', 'pull_and_validate_study',
                  '_pinned_inputs', '_standby_environment',
                  'collect_valid_studies', 'import_into_standby_database',
                  'create_derived_tables_in_standby_database', 'verify_studies_exist'}
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name in wanted:
                node.decorator_list = [d for d in node.decorator_list if isinstance(d, ast.Name) and d.id == "contextmanager"]
                nodes.append(node)
        self.assertEqual(len(nodes), len(wanted))
        self.env = dict(Path=Path, AirflowException=RuntimeError, contextmanager=contextmanager,
                        logging=logging, os=os, target_buckets=target_buckets, _start_write_stage=Mock(),
                        sys=SimpleNamespace(executable='python'),
                        VALIDATE_SCRIPT_PATH='/importer/validateStudies.py',
                        IMPORT_SCRIPT_PATH='/importer/metaImport.py',
                        PUBLIC_PORTAL_URL='https://www.cbioportal.org',
                        parse_study_source=parse_study_source, DEFAULT_BUCKET=DEFAULT_BUCKET,
                        _skip_if_requested=Mock(), _activate_standby_properties=Mock(),
                        _study_data_path=Mock(return_value='/tmp/study'),
                        _run_and_stream=Mock(return_value=SimpleNamespace(returncode=0)))
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(source), 'exec'), self.env)

    def test_public_resolves_bucket_studies_without_a_manifest(self):
        source = f's3://{DEFAULT_BUCKET}/study'
        self.env.update(resolve_studies=Mock(return_value=[source]), SKIPPABLE_TASK_IDS=[])
        ti = Mock()
        self.assertEqual(
            self.env['verify_studies_exist'](['study'], {'target': 'public', 'buckets': []}, ti),
            [source])
        ti.xcom_push.assert_not_called()

    def test_command_streaming_and_timeout(self):
        source = Path(__file__).resolve().parents[1] / 'dags/import_containerized_dag.py'
        node = next(n for n in ast.parse(source.read_text()).body
                    if isinstance(n, ast.FunctionDef) and n.name == '_run_and_stream')
        env = dict(os=os, signal=signal, subprocess=subprocess,
                   logger=logging.getLogger(self.id()))
        exec(compile(ast.Module(body=[node], type_ignores=[]), str(source), 'exec'), env)
        result = env['_run_and_stream']([sys.executable, '-c', 'print("hello")'], timeout=5)
        self.assertEqual(result.stdout, 'hello')
        with self.assertRaises(subprocess.TimeoutExpired):
            env['_run_and_stream']([sys.executable, '-c', 'import time; time.sleep(10)'], timeout=0.1)

    def test_public_cannot_drop_a_selected_study(self):
        with self.assertRaisesRegex(RuntimeError, 'Every selected'):
            self.env['collect_valid_studies'](['study', None], {'target': 'public'})
        self.assertEqual(['study'], self.env['collect_valid_studies'](['study'], {'target': 'public'}))

    def test_public_import_reads_the_study_without_the_reference_bundle(self):
        self.env['import_into_standby_database'](['study'], {'target': 'public'})
        command = self.env['_run_and_stream'].call_args.args[0]
        self.assertEqual(command[1], '/importer/metaImport.py')
        self.assertIn('-n', command)
        self.assertNotIn('-p', command)
        self.env['_run_and_stream'].return_value.returncode = 1
        with self.assertRaisesRegex(Exception, 'Import failed'):
            self.env['import_into_standby_database'](['study'], {'target': 'public'})

    def test_marks_only_imported_ids_available_after_rebuild(self):
        run = self.env['_run_and_stream']
        self.env['create_derived_tables_in_standby_database'](
            ['study', 's3://cdsi-testing/other'], {'target': 'public'})
        self.env['_activate_standby_properties'].assert_called_once_with('public')
        self.assertEqual([c.args[0] for c in run.call_args_list], [
            ['python', '/importer/metaImport.py', 'derive-tables', '--derived-table-sql', '/tmp/clickhouse.sql'],
            ['python', '/importer/cbioportalImporter.py', 'make-studies-available', '-ids', 'study,other']])

    def test_rebuild_and_availability_errors_fail_task(self):
        for codes, message in [([1], 'rebuild failed'), ([0, 1], 'mark studies available')]:
            with self.subTest(codes=codes):
                run = self.env['_run_and_stream']
                run.reset_mock()
                run.side_effect = [SimpleNamespace(returncode=c) for c in codes]
                with self.assertRaisesRegex(Exception, message):
                    self.env['create_derived_tables_in_standby_database'](['study'], {'target': 'public'})
                self.assertEqual(run.call_count, len(codes))

    def test_skipped_import_does_not_publish_selected_studies(self):
        self.env['create_derived_tables_in_standby_database'](
            ['study'], {'target': 'public', 'skip_tasks': ['import_into_standby_database']})
        self.env['_run_and_stream'].assert_called_once()

    def test_transfer_after_import_requires_rebuild(self):
        task_id = 'create_derived_tables_in_standby_database'
        self.env['SKIPPABLE_TASK_IDS'] = [task_id]
        with self.assertRaisesRegex(RuntimeError, 'before transferring traffic'):
            self.env['_validate_skips']({'skip_tasks': [task_id]})

    def test_public_validation_reads_the_study_and_a_failure_stops_the_run(self):
        self.env['_run_and_stream'].return_value.returncode = 0
        self.assertEqual('study', self.env['pull_and_validate_study']('study', {'target': 'public'}))
        command = self.env['_run_and_stream'].call_args.args[0]
        self.assertEqual(command[1], '/importer/validateStudies.py')
        self.assertNotIn('-p', command)
        self.assertNotIn('-n', command)
        self.assertEqual(command[command.index('-u') + 1], 'https://www.cbioportal.org')
        self.env['_run_and_stream'].return_value.returncode = 1
        with self.assertRaisesRegex(RuntimeError, 'failed validation'):
            self.env['pull_and_validate_study']('study', {'target': 'public'})

    def test_non_public_validation_skips_portal_checks(self):
        self.env['pull_and_validate_study']('study', {'target': 'triage'})
        command = self.env['_run_and_stream'].call_args.args[0]
        self.assertIn('-n', command)
        self.assertNotIn('-u', command)


if __name__ == '__main__':
    unittest.main()


class FailureReportingTests(unittest.TestCase):
    def setUp(self):
        source = Path(__file__).resolve().parents[1] / 'dags/import_containerized_dag.py'
        tree = ast.parse(source.read_text())
        node = next(n for n in ast.walk(tree)
                    if isinstance(n, ast.FunctionDef) and n.name == 'report_failure')
        node.decorator_list = []
        self.run_command = Mock()
        env = dict(AirflowException=RuntimeError, logging=logging,
                   _run_and_stream=self.run_command,
                   _script=lambda *args, **kwargs: 'mark-abandoned',
                   _manage_props_path=lambda database: database + '.properties')
        exec(compile(ast.Module(body=[node], type_ignores=[]), str(source), 'exec'), env)
        self.report_failure = env['report_failure']

    def test_failed_preflight_does_not_reset_another_import(self):
        # GIVEN a failed preflight and a clone that never ran
        run = Mock()
        run.get_task_instances.return_value = [SimpleNamespace(state='failed')]
        run.get_task_instance.side_effect = lambda name: SimpleNamespace(state='upstream_failed')

        # WHEN / THEN the DAG fails and shared state is not modified
        with self.assertRaisesRegex(RuntimeError, 'import tasks failed'):
            self.report_failure(ti=SimpleNamespace(get_dagrun=lambda: run), params={'target': 'public'})
        self.run_command.assert_not_called()

    def test_failed_import_after_clone_marks_abandoned_and_fails_run(self):
        # GIVEN an import failure after the clone completed
        run = Mock()
        run.get_task_instances.return_value = [SimpleNamespace(state='failed')]
        run.get_task_instance.side_effect = lambda name: SimpleNamespace(
            state='success' if name == 'clone_live_database_into_standby' else 'upstream_failed')

        # WHEN / THEN cleanup runs and the DAG still fails
        with self.assertRaisesRegex(RuntimeError, 'import tasks failed'):
            self.report_failure(ti=SimpleNamespace(get_dagrun=lambda: run), params={'target': 'public'})
        self.run_command.assert_called_once_with(['bash', '-c', 'mark-abandoned'], check=True)

    def test_failed_clone_does_not_overwrite_unknown_lock_owner(self):
        # GIVEN a failed clone whose lock ownership is unknown
        run = Mock()
        run.get_task_instances.return_value = [SimpleNamespace(state='failed')]
        run.get_task_instance.side_effect = lambda name: SimpleNamespace(state='failed')

        # WHEN / THEN the DAG fails without changing shared state
        with self.assertRaisesRegex(RuntimeError, 'import tasks failed'):
            self.report_failure(ti=SimpleNamespace(get_dagrun=lambda: run), params={'target': 'public'})
        self.run_command.assert_not_called()

    def test_failure_after_transfer_does_not_mark_switched_database_abandoned(self):
        # GIVEN traffic has switched but a later task failed
        run = Mock()
        run.get_task_instances.return_value = [SimpleNamespace(state='failed')]
        run.get_task_instance.return_value = SimpleNamespace(state='success')

        # WHEN / THEN the DAG fails without changing the switched state
        with self.assertRaisesRegex(RuntimeError, 'import tasks failed'):
            self.report_failure(ti=SimpleNamespace(get_dagrun=lambda: run), params={'target': 'public'})
        self.run_command.assert_not_called()

    def test_partially_failed_transfer_preserves_management_for_reconciliation(self):
        run = Mock()
        run.get_task_instances.return_value = [SimpleNamespace(state="failed")]
        run.get_task_instance.side_effect = lambda name: SimpleNamespace(
            state="failed" if name == "transfer_deployment_color" else "success")
        with self.assertRaisesRegex(RuntimeError, "import tasks failed"):
            self.report_failure(ti=SimpleNamespace(get_dagrun=lambda: run), params={"target": "public"})
        self.run_command.assert_not_called()
