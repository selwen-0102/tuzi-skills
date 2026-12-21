'use strict';
const Module=require('node:module');
const path=require('node:path');
module.exports=(source,filename)=>{
 const resolved=path.resolve(filename);
 const compiled=new Module(resolved,module);
 compiled.filename=resolved;
 compiled.paths=Module._nodeModulePaths(path.dirname(resolved));
 compiled._compile(source,resolved);
 return compiled.exports;
};
