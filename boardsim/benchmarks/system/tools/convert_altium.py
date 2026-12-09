"""Convert an Altium .PcbDoc to .kicad_pcb with KiCad's own Altium importer.

Needs KiCad's `pcbnew` Python module (tested with KiCad 7.0.11 from Ubuntu apt:
`apt-get install --no-install-recommends kicad`). KiCad 7's LoadBoard() does not
auto-detect .PcbDoc, so the Altium plugin is named explicitly.

    python3 convert_altium.py in.PcbDoc out.kicad_pcb

Known importer limits (KiCad 7): the layer stack-up is NOT written to the
.kicad_pcb (board thickness defaults to 1.6 mm, no (stackup) block), some
Altium dimension objects are dropped, and Altium mechanical layers land on
Eco/User layers. Copper, pads, vias, tracks and poured (filled) zones import.
"""
import sys

import pcbnew


def main(src: str, dst: str) -> None:
    board = pcbnew.LoadBoard(src, pcbnew.IO_MGR.ALTIUM_DESIGNER)
    bb = board.GetBoardEdgesBoundingBox()
    print(
        f"{src}: {board.GetCopperLayerCount()} Cu layers, "
        f"{len(board.GetFootprints())} footprints, {len(board.GetTracks())} tracks+vias, "
        f"{board.GetAreaCount()} zones, edge bbox "
        f"{pcbnew.ToMM(bb.GetWidth()):.2f} x {pcbnew.ToMM(bb.GetHeight()):.2f} mm"
    )
    pcbnew.SaveBoard(dst, board)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
