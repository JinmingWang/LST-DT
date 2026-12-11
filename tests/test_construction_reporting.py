"""Clearance transients must not be confused with active work-zone entries."""
from copy import deepcopy
import unittest

from lstdt.studies.construction_report import classifyClosureEntries


class ConstructionReportingTests(unittest.TestCase):
    def setUp(self):
        self.result={'work_project':{'state':{'time':7200},'trace':[
            {'time':3900,'phase':'setup','occupied':True},
            {'time':3960,'phase':'work','occupied':False}]},
            'closure':{'transitions':[{'time':300,'closed':True}],
                       'entry_violations':[{'time':301,'vehicle':'committed_turn','edge':'site'}]}}

    def testActivationStepCanClearWithoutChangingRawRecord(self):
        original=deepcopy(self.result)
        counts=classifyClosureEntries(self.result,3600,1)
        self.assertEqual(counts,{'raw_entry_flags':1,'initial_clearing_entries':1})
        self.assertEqual(self.result,original)

    def testLaterSetupEntryStillFails(self):
        self.result['closure']['entry_violations'][0]['time']=302
        with self.assertRaisesRegex(ValueError,'beyond the initial clearing step'):
            classifyClosureEntries(self.result,3600,1)

    def testProductiveWorkEntryStillFails(self):
        self.result['closure']['entry_violations'][0]['time']=361
        with self.assertRaises(ValueError):classifyClosureEntries(self.result,3600,1)

    def testOccupiedWorkCannotBeExcusedByEarlierClearing(self):
        self.result['work_project']['trace'][1]['occupied']=True
        with self.assertRaisesRegex(ValueError,'occupied site'):
            classifyClosureEntries(self.result,3600,1)


if __name__=='__main__':unittest.main()
