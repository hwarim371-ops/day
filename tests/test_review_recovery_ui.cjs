const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const app=fs.readFileSync('app/web/app.js','utf8'),nodes=new Map();
const node=id=>{
 if(!nodes.has(id)) nodes.set(id,{value:'',textContent:'',disabled:false,focus(){this.focused=true;},classList:{toggle(name,value){this[name]=value;}}});
 return nodes.get(id);
};
let shown,notice,calls=0;
const ctx=vm.createContext({$:node,$$:()=>[],data:null,drawerDirty:false,reviewFilter:'saved',proposalSignature:'old',
 showView:view=>{shown=view;},updateReviewControls:()=>{},toast:text=>{notice=text;},api:()=>{calls++;},reviewDrafts:new Map([['saved',{rooms:'A1'}]])});
vm.runInContext(app.slice(app.indexOf('function unstartedCollectionFailure('),app.indexOf('function render() {')),ctx);
vm.runInContext(app.slice(app.indexOf('function reviewDiagnosis('),app.indexOf('function reviewAction(')),ctx);
const failure={kind:'collect',state:'failed',completed:0,total:0,message:'수집 시작 전 연결 단계에서 실행이 종료되었습니다. 마지막 저장 결과는 유지됩니다. [GITHUB_CANCELLED; 실행 47001887798]'};
assert.equal(ctx.unstartedCollectionFailure(failure),true);
for(const job of [null,{...failure,kind:'apply'},{...failure,state:'running'},{...failure,completed:1},{...failure,worker_started:true},
 {...failure,message:'수집 또는 저장 중 종료 [GITHUB_FAILURE]'}, {...failure,message:'수집 시작 전 일반 네트워크 오류'}]) assert.equal(ctx.unstartedCollectionFailure(job),false);
assert.equal(ctx.unstartedCollectionFailure({...failure,message:'[GITHUB_FAILURE]',worker_started:false}),true);
assert.equal(ctx.unstartedCollectionFailure({...failure,message:'[GITHUB_FAILURE]',stage:'authenticate'}),true);
ctx.renderJobAlert();assert.equal(node('#jobAlert').classList.hidden,true);
ctx.data={daily_warning:'전일 자동 수집 기록 미확인'};ctx.renderJobAlert();
assert.equal(node('#dailyWarning').classList.hidden,false);
assert.equal(node('#dailyWarning').textContent,ctx.data.daily_warning);
ctx.data={job:failure,busy:false};ctx.renderJobAlert();
assert.equal(node('#dailyWarning').classList.hidden,true);
assert.equal(node('#jobAlertMessage').textContent,failure.message);
assert.equal(node('#jobStartupRecovery').classList.hidden,false);
node('#reviewSearch').value='old search';node('#batchCollectScope').value='saved';
ctx.prepareReviewRetry();
assert.equal(shown,'changes');assert.equal(ctx.reviewFilter,'all');assert.equal(node('#reviewSearch').value,'');
assert.equal(node('#batchCollectScope').value,'all');assert.equal(calls,0);assert.equal(ctx.reviewDrafts.size,1);
assert.match(notice,/대상과 날짜/);
ctx.data.busy=true;shown=null;ctx.prepareReviewRetry();assert.equal(shown,null);
assert.match(ctx.reviewDiagnosis({review_reason_type:'pricing',result:{room_checks:[{price_issue:'closed_hidden'}]}}).title,/금액 미표시/);
assert.match(ctx.reviewDiagnosis({review_reason_type:'availability'}).action,/휴무·판매 중지/);
assert.match(ctx.reviewDiagnosis({review_reason_type:'inventory'}).action,/묶음 상품/);
assert.equal(ctx.reviewDiagnosis({result:{status:'원본 미확인'}}),null);
console.log('PASS cancelled startup detection, original error retention, review-only recovery navigation with zero dispatches, draft preservation and precise issue guidance');
