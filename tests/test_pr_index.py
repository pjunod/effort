import copy
import json
from pathlib import Path
import tempfile
import unittest
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import os
import effort
os.environ['CODEX_HOME'] = str(effort.ROOT / 'claude/effort-registry-tests-no-codex')  # Never the real Codex logs.
import pr_index


class PRIndexTest(unittest.TestCase):
    def setUp(self):
        scratch = effort.ROOT / 'gpt/effort-registry-pr-tests'; scratch.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(dir=scratch)
        self.root = Path(self.temp.name)
        self.reg = effort.Registry(self.root/'store')
        data={'title':'Goal','request':'Original','outcome':'Done','criteria':['Accept'],'next':'Continue'}
        self.doc=self.reg.mutate(None,'create',data,None,'create','codex','working',lambda _:effort.create_document(data,self.root))[0]['effort']
        self.index={'observed_at':'2026-11-17T18:00:00+00:00','coverage':[],'pull_requests':[
            {'url':'https://github.com/owner/repo/pull/1','title':'Task','repository':'owner/repo','role':'task','reason':'Source-backed match','confidence':'mapped','efforts':[self.doc['id']]}]}

    def tearDown(self):
        self.reg.db.close(); self.temp.cleanup()

    def test_install_preserves_efforts_and_retains_previous_snapshot(self):
        self.assertEqual(pr_index.read(self.reg.directory)['pull_requests'],[])
        pr_index.install(self.reg,self.index)
        updated=copy.deepcopy(self.index); updated['observed_at']='2026-11-17T18:01:00+00:00'
        pr_index.install(self.reg,updated)
        self.assertEqual(pr_index.read(self.reg.directory),updated)
        self.assertEqual(self.reg.get(self.doc['id']),self.doc)
        self.assertEqual(len(list((self.reg.directory/'pr-index-history').glob('*.json'))),1)
        with self.assertRaisesRegex(ValueError,'older'):pr_index.install(self.reg,self.index)
        self.assertEqual(pr_index.read(self.reg.directory),updated)

    def test_mapping_requires_real_effort_and_canonical_pr_url(self):
        for url in ['javascript:alert(1)','https://evil.example/pull/1','https://github.com/a/b/issues/1']:
            bad=copy.deepcopy(self.index);bad['pull_requests'][0]['url']=url
            with self.assertRaises(ValueError):pr_index.install(self.reg,bad)
        bad=copy.deepcopy(self.index);bad['pull_requests'][0]['efforts']=['E-MISSING']
        with self.assertRaises(ValueError):pr_index.install(self.reg,bad)
        bad=copy.deepcopy(self.index);bad['pull_requests']*=2
        with self.assertRaisesRegex(ValueError,'Duplicate'):pr_index.install(self.reg,bad)
        self.assertFalse((self.reg.directory/'pull-requests.json').exists())
