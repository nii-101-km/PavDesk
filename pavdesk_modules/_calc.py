"""Short-lived UNO worker, run by the Python installation providing pyuno."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid

import uno
from com.sun.star.beans import PropertyValue
from com.sun.star.connection import NoConnectException


def prop(name, value):
    p = PropertyValue()
    p.Name, p.Value = name, value
    return p


def main(request):
    pipe = 'pavlusha_' + uuid.uuid4().hex
    with tempfile.TemporaryDirectory(prefix='pavlusha-lo-profile-') as profile:
        proc = subprocess.Popen([request['soffice'], '-env:UserInstallation=' + Path(profile).as_uri(),
            '--headless', '--norestore', '--nodefault', '--nofirststartwizard',
            '--accept=pipe,name=' + pipe + ';urp;StarOffice.ComponentContext'],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        doc = None
        try:
            local = uno.getComponentContext()
            resolver = local.ServiceManager.createInstanceWithContext('com.sun.star.bridge.UnoUrlResolver', local)
            for _ in range(200):
                try:
                    ctx = resolver.resolve('uno:pipe,name=' + pipe + ';urp;StarOffice.ComponentContext')
                    break
                except NoConnectException:
                    if proc.poll() is not None:
                        raise RuntimeError('LibreOffice stopped during startup')
                    time.sleep(.1)
            else:
                raise RuntimeError('LibreOffice startup timed out')
            desktop = ctx.ServiceManager.createInstanceWithContext('com.sun.star.frame.Desktop', ctx)
            source = 'private:factory/scalc' if request['action']=='create' else Path(request['source']).as_uri()
            doc = desktop.loadComponentFromURL(source, '_blank', 0,
                (prop('Hidden', True), prop('ReadOnly', request['action'] in ('inspect','read')),
                 prop('MacroExecutionMode', 0), prop('UpdateDocMode', 0)))
            if doc is None:
                raise RuntimeError('Could not open workbook')
            if request['action'] == 'create':
                doc.Sheets.getByIndex(0).Name=request['sheet']
            if request['action'] == 'inspect':
                sheets=[]
                for name in doc.Sheets.ElementNames:
                    sheet=doc.Sheets.getByName(name)
                    cursor=sheet.createCursor();cursor.gotoEndOfUsedArea(True)
                    area=cursor.getRangeAddress()
                    sheets.append({'name':name,'rows':area.EndRow+1,'columns':area.EndColumn+1})
                return {'sheets':sheets}
            if request['action'] == 'read':
                if not doc.Sheets.hasByName(request['sheet']):
                    return {'error': 'Unknown sheet. Use ods_inspect to list sheet names.'}
                sheet = doc.Sheets.getByName(request['sheet'])
                area = sheet.getCellRangeByName(request['range'])
                addr = area.getRangeAddress()
                cells = []
                for row in range(addr.StartRow, addr.EndRow + 1):
                    for col in range(addr.StartColumn, addr.EndColumn + 1):
                        cell = sheet.getCellByPosition(col, row)
                        kind = cell.Type.value
                        cells.append({'row': row + 1, 'column': col + 1, 'type': kind,
                            'formula': cell.Formula if kind == 'FORMULA' else None,
                            'value': cell.Value if kind in ('VALUE', 'FORMULA') else (cell.String if kind == 'TEXT' else None),
                            'display': cell.String, 'error': cell.Error})
                return {'cells': cells}
            formulas = {}
            for edit in request.get('edits', []):
                if not doc.Sheets.hasByName(edit['sheet']):
                    return {'error': 'Unknown sheet. Check the sheet name in edits.'}
                cell = doc.Sheets.getByName(edit['sheet']).getCellRangeByName(edit['cell'])
                key = (edit['sheet'], edit['cell'])
                if 'formula' in edit:
                    cell.Formula = edit['formula']
                    formulas[key] = cell
                    continue
                formulas.pop(key, None)
                if edit['value'] is None:
                    cell.clearContents(23)
                elif isinstance(edit['value'], str):
                    cell.String = edit['value']
                else:
                    cell.Value = float(edit['value'])
            doc.calculateAll()
            for (sheet, address), cell in formulas.items():
                if cell.Type.value != 'FORMULA' or cell.Error:
                    return {'error': f'Invalid Calc formula at {sheet}.{address} (error {cell.Error}). '
                            "Use '=' and ';' between arguments, e.g. =MAX(0;D2-C2). No file saved."}
            doc.storeAsURL(Path(request['output']).as_uri(),
                (prop('FilterName', 'calc8'), prop('Overwrite', False)))
            if request['action'] == 'create':
                return {'sheet': request['sheet']}
            return {'edited': len(request['edits']), 'recalculated': True}
        finally:
            if doc is not None:
                try:
                    doc.close(True)
                except Exception:
                    pass
            # The process has its own profile and session, never an existing desktop.
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except ProcessLookupError:
                pass
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


if __name__ == '__main__':
    try:
        print(json.dumps(main(json.load(sys.stdin)), ensure_ascii=False, allow_nan=False))
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        sys.exit(1)
