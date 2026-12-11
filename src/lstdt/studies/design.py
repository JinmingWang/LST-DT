"""Compile explicit LLM-authored lane/connection edits into a validated SUMO asset.

This compiler does not choose roads or interventions. The caller supplies the
specific design after reading the review packet. Junction connections and TLS
indices are rebuilt by netconvert; full OD coverage is checked before admission.
"""
from pathlib import Path
import shutil
import subprocess
import xml.etree.ElementTree as element_tree

from lstdt.io import atomic_write_json, read_json


def buildLaneDesign(source, output, lane_counts, connection_edits=None):
    source = Path(source); output = Path(output)
    if output.exists():raise ValueError('Design output already exists')
    if not lane_counts:raise ValueError('Explicit lane edits required')
    original = element_tree.parse(source / 'fixed.net.xml').getroot()
    edges = {row.get('id'):row for row in original.findall('edge') if not row.get('id').startswith(':')}
    for edge_id, count in lane_counts.items():
        if edge_id not in edges or type(count) is not int or not 1 <= count <= 5:
            raise ValueError('Unknown edge or invalid lane count')
    output.mkdir(parents=True)
    prefix = output / 'plain'
    process = subprocess.run(['netconvert','--sumo-net-file',str(source / 'fixed.net.xml'),
                              '--plain-output-prefix',str(prefix), '--no-warnings','true'],
                             capture_output=True,text=True,timeout=120)
    if process.returncode:raise ValueError(process.stderr)
    affected_nodes = {edges[key].get(side) for key in lane_counts for side in ['from','to']}
    edge_tree = element_tree.parse(output / 'plain.edg.xml')
    for edge in edge_tree.getroot().findall('edge'):
        if edge.get('id') in lane_counts:edge.set('numLanes', str(lane_counts[edge.get('id')]))
    edge_tree.write(output / 'plain.edg.xml',encoding='utf-8',xml_declaration=True)
    for name in ['plain.con.xml', 'plain.tll.xml']:
        tree = element_tree.parse(output / name)
        for row in list(tree.getroot()):
            source_edge = edges.get(row.get('from'))
            if (row.tag == 'connection' and source_edge is not None and source_edge.get('to') in affected_nodes) or (row.tag == 'tlLogic' and row.get('id') in affected_nodes):
                tree.getroot().remove(row)
        if name == 'plain.con.xml':
            original_pairs = {(row.get('from'), row.get('to')) for row in original.findall('connection')}
            for connection in connection_edits or []:
                if (connection['from'], connection['to']) not in original_pairs:raise ValueError('Lane compiler only retains existing movement pairs')
                element_tree.SubElement(tree.getroot(), 'connection', **{key:str(value) for key,value in connection.items()})
        tree.write(output / name,encoding='utf-8',xml_declaration=True)
    process = subprocess.run(['netconvert','--node-files',str(output / 'plain.nod.xml'),
                              '--edge-files',str(output / 'plain.edg.xml'),
                              '--connection-files',str(output / 'plain.con.xml'),
                              '--tllogic-files',str(output / 'plain.tll.xml'),
                              '--output-file',str(output / 'fixed.net.xml'),'--no-turnarounds','true',
                              '--tls.default-type','static','--no-warnings','true'],capture_output=True,text=True,timeout=120)
    if process.returncode:raise ValueError(process.stderr)
    compiled = element_tree.parse(output / 'fixed.net.xml').getroot()
    for edge_id, count in lane_counts.items():
        old_count = len(edges[edge_id].findall('lane'))
        for lane_index in range(old_count, count):
            if not any(row.get('from') == edge_id and row.get('fromLane') == str(lane_index) and not row.get('to','').startswith(':') for row in compiled.findall('connection')):
                raise ValueError('New lane has no usable junction connection')
    tree = element_tree.parse(output / 'fixed.net.xml')
    for logic in tree.getroot().findall('tlLogic'):
        logic.set('type','actuated')
        for phase in logic.findall('phase'):
            if any(value in phase.get('state') for value in 'Gg') and 'y' not in phase.get('state'):
                phase.set('minDur','10');phase.set('maxDur','45')
    tree.write(output / 'adaptive.net.xml',encoding='utf-8',xml_declaration=True)
    # These edits retain edge connectivity and OD paths. Admission rejects any lost connection.
    shutil.copyfile(source / 'routes.json',output / 'routes.json')
    shutil.copyfile(source / 'types.rou.xml',output / 'types.rou.xml')
    atomic_write_json(output / 'design.json',{'lane_counts':lane_counts,'connection_edits':connection_edits or [],'source':str(source)})
    return output
