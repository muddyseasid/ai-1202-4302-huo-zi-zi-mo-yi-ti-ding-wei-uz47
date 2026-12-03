from dataclasses import replace

from typecase.face_impressions.service import head
from typecase.glyph_variants.service import prepare
from typecase.drawer_locator.service import retrieve
from typecase.orientation_check.service import decide
from typecase.loan_desk_events.service import snapshot
from typecase.primitives import Problem, RequestFrame
from tests import Workspace


class TestDecision(Workspace):
    def choose(self, *, facts=None, altered=None, at=None):
        with self.desk.store.transaction() as tx:
            edition=head(tx)
            live=snapshot(tx,edition,self.at if at is None else at)
        frame=RequestFrame.read({**self.case['normal'],'facts':facts or self.case['normal']['facts'],
                                'at':self.at if at is None else at},self.reader)
        terms=prepare(frame,edition)
        supply=retrieve(terms,edition,frame,live)
        if altered is not None:
            hits=[]
            for hit in supply.hits:
                row=hit.row
                if row['key']=='desk-a':
                    row={**row,'fields':{**row['fields'],**altered}}
                hits.append(replace(hit,row=row))
            supply=replace(supply,hits=tuple(hits))
        return decide(supply,live,frame,terms),supply

    def test_business_rules_select_expected_result(self):
        self.install_catalog()
        self.install_observations()
        choices, evidence=self.choose()
        self.assertGreater(len(evidence.hits),0)
        self.assertEqual(choices.allowed[0].reason,self.case['expect']['baseline'])
        self.assertTrue(choices.allowed[0].details)

    def test_head_height_or_edition_mismatch(self):
        self.install_catalog()
        self.install_observations()
        choices, _ = self.choose(facts={**self.case['normal']['facts'], **{'height_mm': 23.4}})
        self.assertIn('HEAD_HEIGHT_OR_EDITION_MISMATCH',{entry.reason for entry in choices.withheld})

    def test_domain_signal_changes_fulfillment_or_visible_results(self):
        self.install_catalog()
        self.install_observations()
        before,_=self.choose()
        for event in self.case['after']:
            self.desk.update(event)
        after,_=self.choose(at=self.at+90)
        evidence = [(r.hit.row['key'],r.reason,r.details) for r in after.allowed]
        previous = [(r.hit.row['key'],r.reason,r.details) for r in before.allowed]
        self.assertNotEqual(evidence,previous)
        self.assertIn('DRAWER_RESERVED', {entry.reason for entry in after.withheld})

    def test_each_candidate_has_exactly_one_disposition(self):
        self.install_catalog()
        self.install_observations()
        choices, supply=self.choose()
        accepted=[entry.hit.row['key'] for entry in (*choices.allowed,*choices.withheld)]
        self.assertCountEqual(accepted,[hit.row['key'] for hit in supply.hits])
        self.assertTrue(all(hit.hit.edition==1 for hit in choices.allowed))

    def test_rejects_unknown_request_facts(self):
        self.install_catalog()
        with self.assertRaisesRegex(Problem,'UNKNOWN_QUERY_FACT'):
            self.choose(facts={**self.case['normal']['facts'],'undefined-runtime-fact':123})

    def test_empty_query_evidence_does_not_admit_out_of_domain_candidate(self):
        self.install_catalog()
        request={**self.case['normal'],'query':'zxqvvpermuted','request':'foreign-input'}
        result=self.desk.lookup(request,self.reader)
        self.assertEqual(result['rows'],[])
        self.assertEqual(result['metrics']['considered'],0)


class TestRemeasurement(Workspace):
    def gauge(self,height,*,at,event='gauge-1',target='desk-a'):
        return self.desk.update({'event':event,'target':target,'revision':1,'kind':'reading','at':at,
                                 'data':{'schema':'north-gauge','height_mm':height}})

    def ask(self,request,at=None,**facts):
        at=self.at if at is None else at
        merged={**self.case['normal']['facts'],'opens':at,'closes':at+300,**facts}
        return self.desk.lookup({**self.case['normal'],'at':at,'facts':merged,'request':request},self.reader)

    def two_matrix_catalog(self):
        feed={'batch':'remeasure-feed','rows':[]}
        for key,drawer,height in (('desk-a','N-08',23.32),('desk-c','N-09',23.4)):
            row=dict(self.case['feed']['rows'][0])
            row.update(key=key,fields={**row['fields'],'drawer':drawer,'height_mm':height})
            feed['rows'].append(row)
        self.desk.stage(feed)
        return self.desk.release({'batch':feed['batch'],'expected':0,'aliases':self.case['aliases'],'at':self.at})

    def test_reading_readmits_matrix_outside_catalog_tolerance(self):
        self.install_catalog()
        before=self.ask('remeasure-before',height_mm=23.4)
        self.assertEqual(before['rows'],[])
        self.assertEqual(before['filters'].get('HEAD_HEIGHT_OR_EDITION_MISMATCH'),1)
        self.gauge(23.39,at=self.at)
        reply=self.ask('remeasure-readmit',height_mm=23.4)
        self.assertEqual([row['key'] for row in reply['rows']],['desk-a'])
        row=reply['rows'][0]
        self.assertEqual(row['reason'],'DRAWER_MATCH')
        self.assertAlmostEqual(row['score'],-0.01)
        details=row['details']
        self.assertEqual(details['measured_height_mm'],23.39)
        self.assertEqual(details['reading_observed_at'],self.at)
        self.assertEqual(details['reading_schema'],'north-gauge')
        self.assertEqual(details['published_height_mm'],23.32)
        self.assertEqual(details['height_delta_mm'],'0.01')
        self.assertEqual(details['remaining_height_tolerance_mm'],0.04)
        self.assertEqual(reply['business_checks']['press']['observed_height_delta_mm'],{'desk-a':'0.01'})

    def test_reading_after_lookup_time_does_not_participate(self):
        self.install_catalog()
        self.gauge(23.39,at=self.at+10)
        early=self.ask('remeasure-cutoff-early',height_mm=23.4)
        self.assertEqual(early['rows'],[])
        self.assertEqual(early['filters'].get('HEAD_HEIGHT_OR_EDITION_MISMATCH'),1)
        late=self.ask('remeasure-cutoff-late',at=self.at+10,height_mm=23.4)
        self.assertEqual([row['key'] for row in late['rows']],['desk-a'])

    def test_conflicting_readings_latest_gauge_signs(self):
        self.install_catalog()
        self.gauge(23.5,at=self.at,event='gauge-first')
        self.gauge(23.39,at=self.at+1,event='gauge-second')
        reply=self.ask('remeasure-conflict',at=self.at+1,height_mm=23.4)
        self.assertEqual([row['key'] for row in reply['rows']],['desk-a'])
        self.assertEqual(reply['rows'][0]['details']['measured_height_mm'],23.39)
        self.assertEqual(reply['rows'][0]['details']['reading_observed_at'],self.at+1)

    def test_latest_reading_out_of_tolerance_withholds(self):
        self.install_catalog()
        self.gauge(23.31,at=self.at,event='gauge-first')
        self.gauge(23.5,at=self.at+1,event='gauge-second')
        reply=self.ask('remeasure-straddle',at=self.at+1)
        self.assertEqual(reply['rows'],[])
        self.assertEqual(reply['filters'].get('HEAD_HEIGHT_OR_EDITION_MISMATCH'),1)

    def test_remeasurement_ranks_by_measured_result(self):
        self.two_matrix_catalog()
        self.gauge(23.315,at=self.at,target='desk-c')
        reply=self.ask('remeasure-ranking')
        self.assertEqual([row['key'] for row in reply['rows']],['desk-c','desk-a'])
        self.assertAlmostEqual(reply['rows'][0]['score'],-0.005)
        self.assertEqual(reply['rows'][0]['details']['measured_height_mm'],23.315)
        self.assertNotIn('measured_height_mm',reply['rows'][1]['details'])

    def test_reading_without_height_leaves_catalog_decision(self):
        self.install_catalog()
        self.desk.update({'event':'probe-1','target':'desk-a','revision':1,'kind':'reading',
                          'at':self.at,'data':{'schema':'probe','quantity':99}})
        reply=self.ask('remeasure-probe')
        self.assertEqual([row['key'] for row in reply['rows']],['desk-a'])
        self.assertNotIn('measured_height_mm',reply['rows'][0]['details'])
