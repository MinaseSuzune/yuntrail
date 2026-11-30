(function(root){
  'use strict';
  const compact = key => String(key).toLowerCase().replace(/[-_]/g,'');
  const targets = {};
  // Captures identify the account/device and client, never the school/service or shared keys.
  const groups = {
    User:['token','device_id','device_name','sys_edition','sys_version','uuid','utc','sign'],
    Yun:['app_edition','platform']
  };
  Object.entries(groups).forEach(([section,keys])=>keys.forEach(key=>targets[compact(key)]={section,key}));
  targets.version=targets.appedition;
  targets.appversion=targets.appedition;
  const protectedKeys=new Set(['school_host','yun_host','school_id','school_name','school_login_url','publickey','privatekey','cipherkeyencrypted','cipherkey','md5key','map_key','table_position_jitter_m','table_duration_jitter_ratio','table_cadence_jitter_spm','split_count','strides'].map(compact));
  const boundary=/(?:^|\s)([A-Za-z][\w-]{0,80})\s*:(?!\/\/)\s*/gi;
  function canApplyField(section,key){
    const target=targets[compact(key)];
    return !!target&&target.section.toLowerCase()===String(section).toLowerCase()&&target.key===key;
  }
  function parseCapture(input){
    if(typeof input!=='string'||input.length>1024*1024)throw Error('粘贴的文本超过 1 MB，请只复制请求头部分。');
    // A continuation is a boundary between HTTP headers, including captures ending every line in a slash.
    const text=input.replace(/[\u00a0\u202f\u2007]/g,' ').replace(/\\\r?\n|`\r?\n/g,'\n');
    const pairs=[],ignored=[],found=new Map();
    const curl=/(?:--header|-H)(?:\s+|=)(?:"((?:\\.|[^"\\])*)"|'([^']*)'|([^\s]+))/g;
    let match;
    while((match=curl.exec(text))){
      const head=(match[1]??match[2]??match[3]).replace(/\\"/g,'"');
      const pos=head.indexOf(':');if(pos>0)pairs.push([head.slice(0,pos).trim(),head.slice(pos+1).trim()]);
    }
    if(!pairs.length){
      for(const rawLine of text.split(/\r?\n/)){
        const line=rawLine.replace(/^\s*(?:GET|POST|PUT|HEAD|PATCH|DELETE|OPTIONS)\s+\S+\s+HTTP\/[\d.]+\s*/i,'');
        const matches=[...line.matchAll(boundary)];
        if(matches.length>1)matches.forEach((m,i)=>pairs.push([m[1],line.slice(m.index+m[0].length,i+1<matches.length?matches[i+1].index:line.length).trim()]));
        else {const item=line.match(/^\s*([\w-]+)\s*:\s*(.*?)\s*$/);if(item)pairs.push([item[1],item[2]]);}
      }
    }
    function add(section,key,value,derived){
      value=String(value).trim();if(!value||/[\r\n]/.test(value))return;
      const id=section+'.'+key;if(!found.has(id))found.set(id,{section,key,values:[],derived:!!derived});
      const item=found.get(id);if(!item.values.includes(value))item.values.push(value);
    }
    pairs.forEach(([key,value])=>{
      const target=targets[compact(key)];
      if(target)add(target.section,target.key,value,false);
      else {const protectedField=protectedKeys.has(compact(key));ignored.push({key,value:protectedField&&/key/i.test(key)?'••••':value,protected:protectedField});}
    });
    const sys=found.get('User.sys_version');
    if(sys&&!found.has('User.sys_edition'))sys.values.forEach(value=>add('User','sys_edition',value,true));
    const entries=[...found.values()];
    if(!entries.length)throw Error('未识别到可用字段，请确认复制了包含 token、deviceId 等内容的请求头。');
    return {entries,ignored,conflicts:entries.filter(x=>x.values.length>1).length};
  }
  root.CaptureParser={parseCapture,canApplyField};
  if(typeof module!=='undefined'&&module.exports)module.exports={parseCapture,canApplyField};
})(typeof globalThis!=='undefined'?globalThis:this);
