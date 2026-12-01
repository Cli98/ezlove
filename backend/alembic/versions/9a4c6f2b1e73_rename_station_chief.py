"""将站长陈明华的显示姓名更正为白莉娜。

Revision ID: 9a4c6f2b1e73
Revises: 8f2c1d4e5a90
"""
from typing import Sequence, Union

from alembic import op


revision: str = "9a4c6f2b1e73"
down_revision: Union[str, None] = "8f2c1d4e5a90"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # 先用原工作人员姓名限定关联用户，避免影响其他同名账号。
    op.execute(
        """
        UPDATE users
           SET nickname = '白莉娜'
         WHERE role = 'worker'
           AND nickname = '陈明华'
           AND id IN (
               SELECT user_id
                 FROM community_workers
                WHERE phone = '13800138000'
                  AND role_label = '站长'
                  AND name = '陈明华'
           )
        """
    )
    op.execute(
        """
        UPDATE community_workers
           SET name = '白莉娜'
         WHERE phone = '13800138000'
           AND role_label = '站长'
           AND name = '陈明华'
        """
    )


def downgrade() -> None:
    # 仅回滚目标站长账号，并保留之后被改成其他姓名的记录。
    op.execute(
        """
        UPDATE users
           SET nickname = '陈明华'
         WHERE role = 'worker'
           AND nickname = '白莉娜'
           AND id IN (
               SELECT user_id
                 FROM community_workers
                WHERE phone = '13800138000'
                  AND role_label = '站长'
                  AND name = '白莉娜'
           )
        """
    )
    op.execute(
        """
        UPDATE community_workers
           SET name = '陈明华'
         WHERE phone = '13800138000'
           AND role_label = '站长'
           AND name = '白莉娜'
        """
    )
