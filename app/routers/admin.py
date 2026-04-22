from fastapi import APIRouter, HTTPException, Response
from fastapi.responses import StreamingResponse
from app.services.backup_service import generate_sql_backup
import io
from datetime import datetime

router = APIRouter(prefix="/admin", tags=["admin"])

@router.get("/backup")
async def get_backup():
    """
    Generate and return a SQL backup of the database.
    """
    sql_content, error = await generate_sql_backup()
    
    if error:
        raise HTTPException(status_code=500, detail=f"Backup generation failed: {error}")
    
    if not sql_content:
        raise HTTPException(status_code=500, detail="Generated backup is empty.")
    
    # Create filename with timestamp
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    filename = f"polyrating_backup_{timestamp}.sql"
    
    # Convert string to byte stream
    stream = io.BytesIO(sql_content.encode())
    
    return StreamingResponse(
        stream,
        media_type="application/sql",
        headers={"Content-Disposition": f"attachment; filename={filename}"}
    )
