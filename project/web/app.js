const $ = id => document.getElementById(id);
const colors = ['#008f83','#b36b16','#666bd3'];
let state = null, paused = false, frozen = [], busy = false, localError = '';
let historyData=null, historyBusy=false, historyAt=0;
async function api(path, data) {
  const response = await fetch('/api/'+path, data === undefined ? {} : {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
  const result = await response.json();
  if (!response.ok) throw Error(result.error || 'Ошибка запроса');
  return result;
}
async function action(fn) {
  if (busy) return;
  busy=true; localError='';
  try {await fn();} catch(e) {localError=e.message;} finally {busy=false; await poll(false);}
}
async function ports() {
  const chosen = $('ports').value;
  const list = await api('ports');
  list.sort((a,b)=>Number(b.usb)-Number(a.usb));
  $('ports').replaceChildren(...list.map(p=>new Option(`${p.device} · ${p.description}`,p.device)));
  if (!list.length) $('ports').add(new Option('USB-порт не найден',''));
  else if (list.some(p=>p.device===chosen)) $('ports').value=chosen;
}
$('refresh').onclick=()=>action(ports);
$('connect').onclick=()=>action(async()=>{
  if(state?.connected) await api('disconnect',{});
  else {paused=false; await api('connect',{port:$('ports').value});}
});
$('demo').onclick=()=>action(async()=>{paused=false; await api('connect',{demo:true});});
$('record').onclick=()=>action(()=>api(state?.recording?'record/stop':'record/start',{}));
$('pause').onclick=()=>{paused=!paused;if(paused) frozen=state?.points || [];render();};
function text(id,value){$(id).textContent=value;}
function fmt(x){return Number.isFinite(x)?x.toFixed(3):'—';}
function render() {
  if(!state)return;
  const s=state, d=s.status;
  $('networkFlow').hidden=!s.hub;
  $('historyPanel').hidden=!s.hub;
  document.querySelector('.toolbar').hidden=!!s.hub;
  $('piLink').hidden=!!s.hub;
  $('logDetails').hidden=!!s.hub;
  text('recordHelp',s.hub?'Запись идёт автоматически. Выберите период в истории ниже и нажмите «Экспорт CSV».':'Нажмите «Записать CSV», повторите тест и остановите запись.');
  text('connectionTitle',s.hub?'WI-FI · СБОР И ХРАНЕНИЕ НА RASPBERRY PI':'USB · ЛОКАЛЬНОЕ ПОДКЛЮЧЕНИЕ');
  if(s.hub){
    text('wifiSignal',Number.isFinite(d.rssi)?`Сигнал ${d.rssi} dBm · ${d.odr} Гц`:'Ожидание подключения ESP');
    text('archiveStatus',`Автозапись · 7 дней · свободно ${(s.disk_free_bytes/1073741824).toFixed(1)} ГБ`);
    if(Date.now()-historyAt>10000&&!historyBusy)loadHistory();
  }
  const live=s.connected&&s.age!==null&&s.age<2&&s.status_age<3&&d.ok&&d.devid===229;
  let label=s.connected?'Ожидание данных':'Не подключён';
  let message='Выберите порт ESP и нажмите «Подключить». Данные остаются на этом ноутбуке.', kind='';
  if(s.connected){message='Порт открыт. Ожидаем протокол тестовой прошивки ADXL345…';kind='warning';}
  if(s.connected&&d.ok===false){label='Ошибка датчика';message=d.devid!==229?`ADXL345 не обнаружен: DEVID 0x${d.devid.toString(16).toUpperCase()} вместо 0xE5. Проверьте питание 3,3 В, GND и контакты SPI.`:'Настройки датчика не прошли проверку. Перезапустите плату и проверьте соединения.';kind='error';}
  else if(live){label=s.demo?'Демо · синтетика':'Поток активен';message=s.demo?'ДЕМОРЕЖИМ: искусственный сигнал, не показания подключённого датчика.':'Датчик отвечает. Поверните плату или слегка постучите по поверхности рядом с ней.';kind=s.demo?'warning':'';}
  else if(s.connected&&s.received){label='Поток остановлен';message='Нет свежих показаний. Проверьте USB, питание и перезапустите подключение.';kind='warning';}
  else if(s.connected&&s.invalid){message='В порту есть данные другого формата. Для этого приложения нужна тестовая прошивка из проекта. См. служебный вывод ниже.';kind='warning';}
  if(s.hub&&!s.connected){label='Нет связи с ESP';message='Сайт на Pi работает. Ожидаем ESP в сети VibrationLab-Pi4; проверьте питание датчика.';kind='warning';}
  if(s.hub&&live){message='Данные поступают по Wi-Fi и автоматически сохраняются на Pi. Историю и CSV можно открыть ниже.';kind='';}
  if(live&&(s.gaps||d.overrun_events||d.queue_drops)){message+=' Обнаружены пропуски: смотрите диагностику потока.';kind='warning';}
  if(s.hub&&Math.abs(s.server_time-Date.now()/1000)>120){message+=' Часы Pi отличаются от часов браузера: даты истории требуют синхронизации.';kind='warning';}
  if(localError||s.error){message=localError||s.error;kind='error';}
  $('notice').className='notice '+kind;text('notice',message);
  text('stateLabel',label);$('liveBadge').className='live-badge '+(live?(s.demo?'demo':'active'):'');
  text('connect',s.connected?'Отключить':'Подключить');$('ports').disabled=s.connected;
  $('connect').disabled=busy; $('record').disabled=busy||(!live&&!s.recording);
  text('record',s.recording?'■ Остановить запись':'● Записать CSV');$('record').className=s.recording?'recording':'';
  $('download').hidden=!s.record_name||s.recording;
  text('pause',paused?'▶ Продолжить':'Ⅱ Пауза графика');
  const last=live?s.points.at(-1):null;
  ['x','y','z'].forEach((a,i)=>{
    text(a,fmt(last?.g[i]));const v=Math.max(-4,Math.min(4,last?.g[i]||0));const bar=$('bar'+a.toUpperCase());
    bar.style.width=Math.abs(v)/4*50+'%';bar.style.left=(v<0?50+v/4*50:50)+'%';
  });
  const mag=last?Math.hypot(...last.g):null;text('magnitude',fmt(mag));
  text('gravity',mag===null?'В покое ожидается ≈ 1 g':mag>.8&&mag<1.2?'В диапазоне 0,8–1,2 g':'Движение или отклонение от 1 g');
  const points=paused?frozen:s.points;
  $('empty').hidden=points.length>0;
  text('sampleCount',s.received.toLocaleString('ru')+' отсчётов'+(paused?' · график на паузе':''));
  text('streamInfo',`${d.odr||100} Гц · ±4 g · FULL_RES · время по номеру отсчёта`);
  drawTime(points,d.odr||100);
  $('metrics').replaceChildren(...s.metrics.map((m,i)=>{
    const tr=document.createElement('tr');const values=['XYZ'[i],...['mean','rms','peak','p2p'].map(k=>live?fmt(m[k]):'—')];
    values.forEach((v,j)=>{const td=document.createElement('td');td.textContent=v;if(!j)td.className='xyz'[i];tr.append(td);});return tr;
  }));
  const spec=live?s.spectrum:null;
  $('peaks').replaceChildren();
  if(spec){spec.peaks.forEach((v,i)=>{const el=document.createElement('span');el.style.color=colors[i];el.textContent='XYZ'[i]+' '+(v===null?'не определён':v.toFixed(2)+' Гц');$('peaks').append(el);});}
  else text('peaks','Нужно 2,56 с непрерывных данных');
  text('fftDetail',`FFT · Ханн · 256 точек · Δf ${((d.odr||100)/256).toFixed(3)} Гц`);
  drawSpectrum(spec,d.odr||100);
  text('idTag',d.devid===undefined?'ID —':'ID 0x'+d.devid.toString(16).toUpperCase());
  const mb=b=>b===undefined?'—':(b/1048576).toFixed(0)+' МБ';
  const rows=[['Датчик',d.ok?'ADXL345 · регистры проверены':d.ok===false?'Ошибка проверки':'Ожидание'],
    ['Flash / PSRAM',mb(d.flash_bytes)+' / '+mb(d.psram_bytes)+(d.psram_bytes===0?' · работа без PSRAM':'')],
    ['Пропуски номеров / перезапуски',s.gaps+' / '+s.restarts],['Переполнения FIFO (события)',d.overrun_events??'—'],
    [s.hub?'Потери очереди измерений':'Потери очереди / USB',s.hub?(d.queue_drops??'—'):`${d.queue_drops??'—'} / ${d.tx_drops??'—'}`],['Прерывания INT1',d.irq_count??'—'],
    ['Строки другого формата',s.invalid]];
  if(s.hub){rows.push(['Датчик в сети',s.device_id||'—'],['Потери сети / ошибки отправки',`${d.net_drops??0} / ${d.net_errors??0}`],['Повторные пакеты',s.duplicates]);}
  $('diagnostics').replaceChildren(...rows.map(([k,v])=>{const div=document.createElement('div'),dt=document.createElement('dt'),dd=document.createElement('dd');dt.textContent=k;dd.textContent=v;div.append(dt,dd);return div;}));
  text('log',s.log.join('\n')||'Пока нет посторонних сообщений');
  text('recordInfo',s.record_name?`${s.recording?'Запись':'Сохранено'}: ${s.record_count} строк · ${s.record_name}`:'CSV сохраняется в папку recordings');
  if(s.hub)text('recordInfo','Автоматический архив на Pi · последние 7 дней');
}
function setupCanvas(id) {
  const canvas=$(id),rect=canvas.getBoundingClientRect(),ratio=window.devicePixelRatio||1;
  canvas.width=Math.round(rect.width*ratio);canvas.height=Math.round(rect.height*ratio);
  const ctx=canvas.getContext('2d');ctx.scale(ratio,ratio);ctx.font='10px -apple-system, sans-serif';
  return {ctx,w:rect.width,h:rect.height};
}
function drawTime(points,odr) {
  const {ctx,w,h}=setupCanvas('chart'),left=45,right=w-15,top=10,bottom=h-27;
  let limit=1.5;for(const p of points)for(const v of p.g)limit=Math.max(limit,Math.abs(v)*1.15);
  for(let i=0;i<=4;i++){
    const y=top+(bottom-top)*i/4;ctx.strokeStyle=i===2?'#d8e0d5':'#edf1e9';ctx.lineWidth=1;ctx.beginPath();ctx.moveTo(left,y);ctx.lineTo(right,y);ctx.stroke();
    ctx.fillStyle='#9aa495';ctx.textAlign='right';ctx.fillText((limit-i*limit/2).toFixed(1),left-9,y+3);
  }
  for(let i=0;i<=5;i++){const x=left+(right-left)*i/5;ctx.fillStyle='#9aa495';ctx.textAlign='center';ctx.fillText(i===5?'сейчас':(i*2-10)+' с',x,h-8);}
  const end=points.at(-1)?.seq??0;
  colors.forEach((color,axis)=>{ctx.strokeStyle=color;ctx.lineWidth=1.6;ctx.beginPath();let prev=null;
    for(const p of points){const x=right+(p.seq-end)/odr/10*(right-left);if(x<left)continue;const y=(top+bottom)/2-p.g[axis]/limit*(bottom-top)/2;
      if(prev===null||p.seq!==prev+1)ctx.moveTo(x,y);else ctx.lineTo(x,y);prev=p.seq;
    }ctx.stroke();
  });
}
function drawSpectrum(spec,odr){
  const {ctx,w,h}=setupCanvas('spectrum'),left=28,right=w-10,bottom=h-19;
  ctx.strokeStyle='#e8ede4';ctx.beginPath();ctx.moveTo(left,bottom);ctx.lineTo(right,bottom);ctx.stroke();
  ctx.fillStyle='#98a18f';ctx.textAlign='center';for(let i=0;i<=4;i++)ctx.fillText((odr/2*i/4).toFixed(1)+' Гц',left+(right-left)*i/4,h-4);
  if(!spec)return;const max=Math.max(.02,...spec.amplitudes.flat());
  spec.amplitudes.forEach((values,axis)=>{ctx.strokeStyle=colors[axis];ctx.lineWidth=1.4;ctx.beginPath();values.forEach((v,i)=>{const x=left+i/(values.length-1)*(right-left),y=bottom-v/max*(bottom-8);if(!i)ctx.moveTo(x,y);else ctx.lineTo(x,y);});ctx.stroke();});
}
let polling=false;
async function poll(schedule=true){
  if(polling){if(schedule)setTimeout(()=>poll(),250);return;}
  polling=true;
  try{state=await api('state');render();}catch(e){text('notice',state?.hub?'Нет связи с Raspberry Pi. Проверьте питание Pi и Ethernet-кабель. Страница подключится автоматически.':'Локальное приложение недоступно. Запустите «Запустить.command».');$('notice').className='notice error';text('stateLabel','Сервер недоступен');$('liveBadge').className='live-badge';['x','y','z','magnitude'].forEach(a=>text(a,'—'));$('record').disabled=true;}
  finally{polling=false;if(schedule)setTimeout(()=>poll(),250);}
}
window.addEventListener('resize',render);
window.addEventListener('resize',()=>drawHistory());
async function loadHistory(){
  if(!state?.hub||historyBusy)return;
  historyBusy=true;historyAt=Date.now();
  const end=state.server_time,start=end-Number($('historyRange').value)*3600;
  const query=`start=${start}&end=${end}`;
  try{
    historyData=await api('history?'+query);historyData.start=start;historyData.end=end;
    $('historyExport').href='/api/export?'+query;
    text('historyInfo',historyData.points.length?`Сохранено ${historyData.points.length} интервалов · усреднение ${historyData.step_seconds} с · исходные отсчёты доступны в CSV`:'За выбранный период пока нет измерений.');
    drawHistory();
  }catch(e){text('historyInfo','Не удалось загрузить историю: '+e.message);}
  finally{historyBusy=false;}
}
function drawHistory(){
  if(!state?.hub||!historyData)return;
  const {ctx,w,h}=setupCanvas('historyChart'),left=48,right=w-18,top=14,bottom=h-30;
  const rows=historyData.points,keys=['rms_x','rms_y','rms_z'];
  let max=.02;for(const p of rows)for(const k of keys)max=Math.max(max,p[k]*1.1);
  for(let i=0;i<=4;i++){const y=top+(bottom-top)*i/4;ctx.strokeStyle='#e8eee3';ctx.beginPath();ctx.moveTo(left,y);ctx.lineTo(right,y);ctx.stroke();ctx.fillStyle='#8a9881';ctx.textAlign='right';ctx.fillText((max*(1-i/4)).toFixed(3),left-8,y+3);}
  const span=historyData.end-historyData.start;
  for(let i=0;i<=4;i++){const t=historyData.start+span*i/4;ctx.textAlign='center';ctx.fillText(new Date(t*1000).toLocaleString('ru',{...(span>86400?{day:'2-digit',month:'2-digit'}:{}),hour:'2-digit',minute:'2-digit'}),left+(right-left)*i/4,h-8);}
  keys.forEach((key,axis)=>{ctx.strokeStyle=colors[axis];ctx.lineWidth=1.8;ctx.beginPath();let last=null;
    for(const p of rows){const x=left+(p.time-historyData.start)/span*(right-left),y=bottom-p[key]/max*(bottom-top);if(last===null||p.time-last>historyData.step_seconds*2)ctx.moveTo(x,y);else ctx.lineTo(x,y);last=p.time;}ctx.stroke();
  });
}
$('historyRange').onchange=loadHistory;
$('historyRefresh').onclick=loadHistory;
ports().catch(e=>{localError=e.message;});poll();
