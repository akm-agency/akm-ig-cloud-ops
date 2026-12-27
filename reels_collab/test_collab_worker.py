import unittest, hashlib, tempfile, pathlib, json
from collab_worker import validate_job, params_for, protect_upload, process, StateError
class Tests(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.TemporaryDirectory(); self.p=pathlib.Path(self.tmp.name); self.video=self.p/'a.mp4'; self.video.write_bytes(b'abc')
  self.job={'key':'a','host':'host','collaborators':['one','two','three'],'caption':'Hi','source_video':'a.mp4','sha256':hashlib.sha256(b'abc').hexdigest(),'requested_time_msk':'2026-12-28T00:00:00+03:00','classification':'unbranded'}
 def tearDown(self): self.tmp.cleanup()
 def test_three_collaborators(self):
  self.assertEqual(json.loads(params_for(self.job)['collaborators']),['one','two','three'])
  self.assertEqual(params_for(self.job)['media_type'],'REELS')
  self.assertNotIn('user_tags',params_for(self.job))
 def test_too_many_and_duplicate(self):
  for co in [['one','two','three','four'],['one','one'],['host'],[]]:
   with self.assertRaises(ValueError): validate_job(dict(self.job,collaborators=co),self.p)
 def test_digest(self):
  validate_job(self.job,self.p)
  with self.assertRaises(ValueError): validate_job(dict(self.job,sha256='0'*64),self.p)
 def test_unknown_classification(self):
  with self.assertRaises(ValueError): validate_job(dict(self.job,classification=None),self.p)
 def test_paid_label(self):
  j=dict(self.job,classification='paid',audience_verified=False)
  with self.assertRaises(ValueError): validate_job(j,self.p)
  j.update(audience_verified=True,minimum_age=18,sponsor_ids=['123'],compliance_evidence='operator confirmed account settings')
  validate_job(j,self.p); self.assertEqual(params_for(j)['is_paid_partnership'],'true')
 def test_upload_destination(self):
  self.assertEqual(protect_upload('https://rupload.facebook.com/ig-api-upload/v27.0/123','123'),'https://rupload.facebook.com/ig-api-upload/v27.0/123')
  with self.assertRaises(ValueError): protect_upload('https://evil.example/123','123')
 def test_ambiguous_intent(self):
  class M:
   def status(self,cid): return 'FINISHED'
   def publish(self,*a): raise AssertionError('must not retry ambiguous publication')
  with self.assertRaises(StateError): process(M(),self.job,{'container':'123','intent':'sent'},lambda _:None,self.video,True)
 def test_prepare_then_publish(self):
  class M:
   def __init__(self): self.calls=[]
   def create(self,j): self.calls.append('create'); return ('123','https://rupload.facebook.com/ig-api-upload/v27.0/123')
   def upload(self,uri,cid,video): self.calls.append('upload')
   def status(self,cid): return 'FINISHED'
   def publish(self,cid): self.calls.append('publish'); return '456'
   def receipt(self,mid): return {'id':mid,'media_product_type':'REELS','username':'host','permalink':'https://www.instagram.com/reel/test/','timestamp':'2026-12-28T00:00:00+03:00'}
  m=M();state={}; saved=[]
  process(m,self.job,state,lambda s:saved.append(dict(s)),self.video,False)
  self.assertEqual(m.calls,['create','upload'])
  process(m,self.job,state,lambda s:saved.append(dict(s)),self.video,True)
  self.assertEqual(m.calls,['create','upload','publish'])
  self.assertEqual(state['status'],'host_published_collabs_pending')
  self.assertTrue(any(x.get('intent') and not x.get('media_id') for x in saved))
if __name__=='__main__': unittest.main()
