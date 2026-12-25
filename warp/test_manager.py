import asyncio
import os
import sqlite3
import tempfile
import time
import unittest
from types import SimpleNamespace as NS
from pathlib import Path
from unittest.mock import patch,AsyncMock,Mock

from warp import agent
import hermes_warp as w

class Unit(unittest.TestCase):
    def test_validation(self):
        cfg=w.parse('۴۴۳،۸۴۴۳\nchatgpt.com\nh2\nv6',22)
        self.assertEqual(cfg['ports'],['443','8443'])
        self.assertIn('--ip v6',agent.unit(cfg))
        compile(w.script('apply',cfg),'agent','exec')
        for bad in ('','22','443,22','0','66000','443,-1','443,443','21819','443\nx.com;whoami','443\n%h.com','443\nauto\nh1'):
            with self.assertRaises(ValueError):w.parse(bad,22)
    def test_env_restore(self):
        with tempfile.TemporaryDirectory() as d:
            base=Path(d);env=base/'.env';root=base/'hermes-warp'
            before=b'API_KEY=fixture\nXRAY_EXECUTABLE_PATH= /var/lib/pg-node/xray-core/xray\n'
            env.write_bytes(before)
            files={n:(w.BASE/n).read_text() for n in ('route.jq','launch.sh')}
            cfg=w.parse('443',22)
            with patch.multiple(agent,ROOT=root,ENV=env,BACKUP=base/'backup',UNIT=base/'mock.service',
                container=lambda:'id',inspect_node=lambda c:agent.BIN,prepare=lambda:(b'exe',b'jq'),
                command=Mock(),recreate=Mock(),legacy_format=lambda *a:'false',health=lambda c:True,
                listening=lambda ports:ports!=[21819],probe=lambda:None,wait_for=lambda f,n:f()),patch.object(agent.time,'sleep'):
                with self.assertRaisesRegex(ValueError,'tunnel'):agent.setup(cfg,files,None)
                self.assertEqual(before,env.read_bytes())
                with patch.object(agent,'probe',return_value={'ms':11}),patch.object(agent,'health',return_value=False):
                    with self.assertRaisesRegex(ValueError,'listener'):agent.setup(cfg,files,None)
                    self.assertEqual(before,env.read_bytes())
                with patch.object(agent,'probe',return_value={'ms':11}):
                    agent.setup(cfg,files,None)
                    self.assertEqual(env.read_bytes().count(b'XRAY_EXECUTABLE_PATH='),1)
                    managed=env.read_bytes()
                    env.write_bytes(managed+b'USER_EDIT=1')
                    with self.assertRaisesRegex(ValueError,'drift'):agent.remove(cfg)
                    env.write_bytes(managed)
                    agent.remove(cfg)
                    self.assertEqual(before,env.read_bytes())

class UI(unittest.IsolatedAsyncioTestCase):
    async def test_confirm(self):
        db=sqlite3.connect(':memory:')
        self.addCleanup(db.close)
        db.execute('CREATE TABLE servers (id, user_id, host, port, username, secret)')
        row=('sample.test',22,'root',None)
        db.execute('INSERT INTO servers VALUES(4,7,?,?,?,?)',row)
        msg=NS(reply_text=AsyncMock(),text='443')
        q=NS(answer=AsyncMock(),message=msg)
        update=NS(effective_user=NS(id=7),callback_query=q,message=msg)
        tasks=[]
        ctx=NS(user_data={},application=NS(create_task=lambda task,**kw:tasks.append(task)))
        bot=NS(private_operator=lambda u:u.effective_user.id==7,ADMIN_DB=db,server_label=lambda *a:'host')
        await w.begin(msg,ctx.user_data,4,row,bot)
        state=ctx.user_data['hermes_warp']
        q.data='hw:'+state['token']+':edit'
        await w.callback(update,ctx,bot)
        await w.text(update,ctx,bot)
        self.assertFalse(tasks)
        q.data='hw:'+state['token']+':yes'
        update.effective_user.id=8
        await w.callback(update,ctx,bot)
        self.assertFalse(tasks)
        update.effective_user.id=7
        db.execute("update servers set host='other.test'")
        await w.callback(update,ctx,bot)
        self.assertFalse(tasks)
        db.execute("update servers set host='sample.test'")
        await w.callback(update,ctx,bot)
        await w.callback(update,ctx,bot)
        self.assertEqual(len(tasks),1)
        tasks[0].close()
if __name__=='__main__':unittest.main()
