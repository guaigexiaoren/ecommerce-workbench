#target photoshop
app.displayDialogs = DialogModes.NO;

function readJson(path) {
    var f = new File(path);
    f.encoding = "UTF-8";
    f.open("r");
    var text = f.read();
    f.close();
    return eval("(" + text + ")");
}

var params = readJson($.getenv("PSD_PARAMS"));
var doc = app.open(new File(params.template));
var layer = doc.layers.getByName(params.layer || "1 (1)");
layer.visible = false;
var opts = new PNGSaveOptions();
opts.interlaced = false;
doc.saveAs(new File(params.out), opts, true, Extension.LOWERCASE);
doc.close(SaveOptions.DONOTSAVECHANGES);
"OK";
